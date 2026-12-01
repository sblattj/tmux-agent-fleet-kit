import { describe, expect, test } from "bun:test";
import type { Message, TranscriptPage } from "../api/types";
import { applyPage, countDiff, countDiffs, emptyTimeline, groupTimeline, lineDiff, preview } from "./model";

const tool = (id: string, status: "ok" | "error" | "running" = "ok"): Message => ({
  id, at: "2026-11-30T20:00:00Z", role: "assistant", kind: "tool",
  tool: { name: "Bash", summary: "ls", input: { command: "ls" }, status, result: status === "running" ? null : "x", diffs: [] },
});
const text = (id: string, t = "hi"): Message => ({ id, at: "2026-11-30T20:00:00Z", role: "assistant", kind: "text", text: t });
const thinking = (id: string): Message => ({ id, at: "2026-11-30T20:00:00Z", role: "assistant", kind: "thinking", text: "hmm" });
const page = (messages: Message[], extra: Partial<TranscriptPage> = {}): TranscriptPage => ({
  lane: "w", sessionId: "s", source: "claude", cursor: "s:1", reset: false, messages, patches: [], ...extra,
});

describe("applyPage", () => {
  test("fresh replaces, later pages append, a repeated id replaces in place", () => {
    let t = applyPage(emptyTimeline(), page([text("a"), text("b")]), true);
    t = applyPage(t, page([text("c"), text("b", "B2")]), false);
    expect(t.messages.map((m) => m.id)).toEqual(["a", "b", "c"]);
    expect(t.messages[1].text).toBe("B2");
    t = applyPage(t, page([text("z")], { reset: true }), true);
    expect(t.messages.map((m) => m.id)).toEqual(["z"]);
  });

  test("a patch updates an earlier tool row's status and result", () => {
    let t = applyPage(emptyTimeline(), page([tool("t1", "running")]), true);
    expect(t.messages[0].tool?.status).toBe("running");
    t = applyPage(t, page([], { patches: [{ id: "t1", status: "error", result: "exit 1", truncated: true }] }), false);
    expect(t.messages[0].tool?.status).toBe("error");
    expect(t.messages[0].tool?.result).toBe("exit 1");
    expect(t.messages[0].tool?.truncated).toBe(true);
    expect(t.pending.size).toBe(0);
  });

  test("a patch for a tool not seen yet waits for it", () => {
    let t = applyPage(emptyTimeline(), page([], { patches: [{ id: "t9", status: "ok", result: "done" }] }), true);
    expect(t.pending.has("t9")).toBe(true);
    t = applyPage(t, page([tool("t9", "running")]), false);
    expect(t.messages[0].tool?.status).toBe("ok");
    expect(t.pending.size).toBe(0);
  });
});

test("an idle page keeps the same timeline object (no re-render)", () => {
  const t = applyPage(emptyTimeline(), page([text("a")]), true);
  expect(applyPage(t, page([]), false)).toBe(t);
  expect(applyPage(t, page([]), true)).not.toBe(t);
});

describe("groupTimeline", () => {
  test("consecutive tool and thinking entries collapse into one work group", () => {
    const items = groupTimeline([text("u"), thinking("th"), tool("t1"), tool("t2"), text("a"), tool("t3")]);
    expect(items.map((i) => i.type)).toEqual(["message", "work", "message", "work"]);
    const w = items[1];
    expect(w.type === "work" && w.messages.map((m) => m.id)).toEqual(["th", "t1", "t2"]);
  });
});

describe("lineDiff", () => {
  test("an edit gives one removed and one added line with context kept", () => {
    const d = lineDiff("a\nb\nc\n", "a\nB\nc\n");
    expect(d).toEqual([
      { op: " ", text: "a" },
      { op: "-", text: "b" },
      { op: "+", text: "B" },
      { op: " ", text: "c" },
    ]);
    expect(countDiff(d)).toEqual({ added: 1, removed: 1 });
  });

  test("a Write (old null) is all added", () => {
    expect(countDiff(lineDiff(null, "x\ny\nz\n"))).toEqual({ added: 3, removed: 0 });
  });

  test("insertions in the middle keep the common lines", () => {
    const d = lineDiff("1\n2\n3\n4", "1\n2\nnew\n3\n4");
    expect(countDiff(d)).toEqual({ added: 1, removed: 0 });
  });

  test("countDiffs sums a MultiEdit's diffs", () => {
    expect(
      countDiffs([
        { path: "f", old: "a\n", new: "b\n" },
        { path: "f", old: "c\nd\n", new: "c\n" },
      ]),
    ).toEqual({ added: 1, removed: 2 });
  });

  test("a huge diff falls back without hanging", () => {
    const a = Array.from({ length: 3000 }, (_, i) => `a${i}`).join("\n");
    const b = Array.from({ length: 3000 }, (_, i) => `b${i}`).join("\n");
    expect(countDiff(lineDiff(a, b))).toEqual({ added: 3000, removed: 3000 });
  });
});

test("preview takes the first line and cuts it", () => {
  expect(preview("one\ntwo")).toBe("one");
  expect(preview("x".repeat(200), 10)).toBe("xxxxxxx...");
});
