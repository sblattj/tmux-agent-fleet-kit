import { afterEach, describe, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { ChatView } from "./ChatView";
import { Markdown } from "./Markdown";
import { createMockApi } from "../api/mock";
import type { Api } from "../api/client";
import type { Message, TranscriptPage } from "../api/types";

afterEach(cleanup);

/** An Api whose transcript() hands out scripted pages (the last one repeats) and records each `after`. */
function scripted(pages: TranscriptPage[]): { api: Api; afters: (string | undefined)[] } {
  const afters: (string | undefined)[] = [];
  let n = 0;
  const api: Api = {
    ...createMockApi(),
    transcript: async (_lane, after) => {
      afters.push(after);
      const page = pages[Math.min(n++, pages.length - 1)];
      return JSON.parse(JSON.stringify(page)) as TranscriptPage;
    },
  };
  return { api, afters };
}

const page = (messages: Message[], extra: Partial<TranscriptPage> = {}): TranscriptPage => ({
  lane: "w1", sessionId: "s1", source: "claude", cursor: "s1:100", reset: false, messages, patches: [], ...extra,
});
const at = "2026-11-30T20:00:00Z";
const text = (id: string, t: string): Message => ({ id, at, role: "assistant", kind: "text", text: t });
const bash = (id: string, status: "ok" | "error" | "running", result: string | null = null): Message => ({
  id, at, role: "assistant", kind: "tool",
  tool: { name: "Bash", summary: `cmd ${id}`, input: { command: `cmd ${id}` }, status, result, diffs: [] },
});

const rowFor = (id: string) => document.querySelector(`[data-id="${id}"]`) as HTMLElement;
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

describe("ChatView on the mock transcript", () => {
  test("consecutive thinking and tool entries collapse into one work group with a row per entry", async () => {
    render(<ChatView lane="demo-api" api={createMockApi()} />);
    await screen.findByText(/I will add the handler next/);
    const groups = document.querySelectorAll(".work-group");
    expect(groups.length).toBe(1);
    const rows = groups[0].querySelectorAll(".tool-row, .thinking-row");
    expect(Array.from(rows).map((r) => r.getAttribute("data-id"))).toEqual(["a1:0", "toolu_01", "toolu_02", "toolu_03"]);
    expect(within(groups[0] as HTMLElement).getByText(/3 tools, 1 error/)).toBeTruthy();
    // text messages stand alone, in order around the group
    const top = Array.from(document.querySelectorAll(".chat > li")).map((li) => li.className.split(" ")[0]);
    expect(top).toEqual(["msg", "msg", "work-group", "msg"]);
  });

  test("the thinking row shows a one-line preview and expands to the full text", async () => {
    render(<ChatView lane="demo-api" api={createMockApi()} />);
    await screen.findByText(/I will add the handler next/);
    const row = rowFor("a1:0");
    expect(row.querySelector(".tool-summary")?.textContent).toContain("The router lives in src/server.py");
    fireEvent.click(within(row).getByRole("button"));
    expect(row.querySelector(".thinking-text")).toBeTruthy();
  });

  test("an Edit row shows +/- counts collapsed and a unified diff when expanded", async () => {
    render(<ChatView lane="demo-api" api={createMockApi()} />);
    await screen.findByText(/I will add the handler next/);
    const row = rowFor("toolu_02");
    expect(row.querySelector(".diff-counts")?.textContent).toBe("+1 -1");
    expect(row.querySelector(".diff")).toBeNull();
    const btn = within(row).getByRole("button");
    fireEvent.click(btn);
    expect(btn.getAttribute("aria-expanded")).toBe("true");
    const diff = row.querySelector(".diff") as HTMLElement;
    expect(diff.querySelector(".diff-path")?.textContent).toBe("src/routes.py");
    const del = diff.querySelectorAll(".dl-del");
    const add = diff.querySelectorAll(".dl-add");
    expect(del.length).toBe(1);
    expect(add.length).toBe(1);
    expect(add[0].textContent).toContain('"/ping": ping');
    fireEvent.click(btn);
    expect(row.querySelector(".diff")).toBeNull();
  });

  test("the error tool is marked and its output shows when expanded", async () => {
    render(<ChatView lane="demo-api" api={createMockApi()} />);
    await screen.findByText(/I will add the handler next/);
    const row = rowFor("toolu_03");
    expect(row.getAttribute("data-status")).toBe("error");
    expect(row.classList.contains("tool-error")).toBe(true);
    expect(within(row).getByRole("img", { name: "error" })).toBeTruthy();
    expect(rowFor("toolu_01").getAttribute("data-status")).toBe("ok");
    fireEvent.click(within(row).getByRole("button"));
    expect(row.querySelector(".tool-result-error")?.textContent).toContain("NameError");
    expect(row.querySelector(".tool-input")?.textContent).toBe("python3 -m pytest -q");
  });

  test("Bash output shows when the row is expanded", async () => {
    render(<ChatView lane="demo-api" api={createMockApi()} />);
    await screen.findByText(/I will add the handler next/);
    const row = rowFor("toolu_01");
    fireEvent.click(within(row).getByRole("button"));
    expect(row.querySelector(".tool-result")?.textContent).toBe("server.py\nroutes.py\n");
  });

  test("text renders as Markdown (inline code) and the notice as a muted line", async () => {
    render(<ChatView lane="demo-api" api={createMockApi()} />);
    const p = await screen.findByText(/I will add the handler next/);
    expect(p.querySelector("code")?.textContent).toBe("ping");
    expect(rowFor("n1").classList.contains("msg-notice")).toBe(true);
  });
});

describe("ChatView with scripted pages", () => {
  test("a running tool shows a spinner, and a later patch updates that earlier row", async () => {
    const { api, afters } = scripted([
      page([bash("t1", "running")], { cursor: "s1:100" }),
      page([], { cursor: "s1:120", patches: [{ id: "t1", status: "ok", result: "done" }] }),
      page([], { cursor: "s1:120" }),
    ]);
    render(<ChatView lane="w1" api={api} />);
    await waitFor(() => expect(rowFor("t1")).toBeTruthy());
    expect(within(rowFor("t1")).getByRole("status", { name: "running" })).toBeTruthy();
    expect(document.querySelector(".tool-spinner")).toBeTruthy();
    await act(() => sleep(1150));
    await waitFor(() => expect(rowFor("t1").getAttribute("data-status")).toBe("ok"));
    expect(document.querySelector(".tool-spinner")).toBeNull();
    // first call has no cursor, the next one sends the cursor of the page before
    expect(afters[0]).toBeUndefined();
    expect(afters[1]).toBe("s1:100");
  });

  test("polls every second with the last cursor, appends new lines, and a reset replaces the list", async () => {
    const { api, afters } = scripted([
      page([text("m1", "first")], { cursor: "s1:10" }),
      page([text("m2", "second")], { cursor: "s1:20" }),
      page([text("x1", "other session")], { sessionId: "s2", cursor: "s2:5", reset: true }),
      page([], { sessionId: "s2", cursor: "s2:5" }),
    ]);
    render(<ChatView lane="w1" api={api} />);
    await screen.findByText("first");
    await act(() => sleep(1100));
    await screen.findByText("second");
    expect(screen.getByText("first")).toBeTruthy();
    await act(() => sleep(1100));
    await screen.findByText("other session");
    expect(screen.queryByText("first")).toBeNull();
    expect(screen.queryByText("second")).toBeNull();
    expect(afters.slice(0, 3)).toEqual([undefined, "s1:10", "s1:20"]);
  }, 8000);

  test("Write and MultiEdit diffs render: a new file is all added, two edits give two diffs", async () => {
    const write: Message = {
      id: "w", at, role: "assistant", kind: "tool",
      tool: { name: "Write", summary: "src/new.py", input: { file_path: "src/new.py" }, status: "ok", result: "ok",
              diffs: [{ path: "src/new.py", old: null, new: "a = 1\nb = 2\n" }] },
    };
    const multi: Message = {
      id: "me", at, role: "assistant", kind: "tool",
      tool: { name: "MultiEdit", summary: "src/x.py", input: { file_path: "src/x.py" }, status: "ok", result: "ok",
              diffs: [{ path: "src/x.py", old: "a\n", new: "b\n" }, { path: "src/x.py", old: "c\n", new: "d\ne\n" }] },
    };
    const { api } = scripted([page([write, multi])]);
    render(<ChatView lane="w1" api={api} />);
    await waitFor(() => expect(rowFor("me")).toBeTruthy());
    expect(rowFor("w").querySelector(".diff-counts")?.textContent).toBe("+2 -0");
    expect(rowFor("me").querySelector(".diff-counts")?.textContent).toBe("+3 -2");
    fireEvent.click(within(rowFor("w")).getByRole("button"));
    expect(rowFor("w").querySelector(".diff-new-file")).toBeTruthy();
    expect(rowFor("w").querySelectorAll(".dl-add").length).toBe(2);
    fireEvent.click(within(rowFor("me")).getByRole("button"));
    expect(rowFor("me").querySelectorAll(".diff").length).toBe(2);
  });

  test("the view follows the bottom; scrolling up shows the jump chip, which brings it back", async () => {
    const { api } = scripted([page([text("m1", "first")], { cursor: "s1:10" }), page([text("m2", "second")], { cursor: "s1:20" }), page([], { cursor: "s1:20" })]);
    render(<ChatView lane="w1" api={api} />);
    await screen.findByText("first");
    const el = screen.getByTestId("chat-scroll");
    // happy-dom has no layout: give the scroller a fixed geometry.
    Object.defineProperty(el, "scrollHeight", { configurable: true, get: () => 1000 });
    Object.defineProperty(el, "clientHeight", { configurable: true, get: () => 200 });
    el.scrollTop = 800;
    fireEvent.scroll(el);
    expect(screen.queryByRole("button", { name: "Jump to latest" })).toBeNull();
    // scroll up: released, chip shows, a new page does not pull the view down
    el.scrollTop = 300;
    fireEvent.scroll(el);
    const chip = await screen.findByRole("button", { name: "Jump to latest" });
    await act(() => sleep(1100));
    await screen.findByText("second");
    expect(el.scrollTop).toBe(300);
    fireEvent.click(chip);
    expect(el.scrollTop).toBe(1000);
    expect(screen.queryByRole("button", { name: "Jump to latest" })).toBeNull();
  }, 6000);

  test("while following, a new page scrolls to the bottom", async () => {
    const { api } = scripted([page([text("m1", "first")], { cursor: "s1:10" }), page([text("m2", "second")], { cursor: "s1:20" }), page([], { cursor: "s1:20" })]);
    render(<ChatView lane="w1" api={api} />);
    await screen.findByText("first");
    const el = screen.getByTestId("chat-scroll");
    let height = 1000;
    Object.defineProperty(el, "scrollHeight", { configurable: true, get: () => height });
    Object.defineProperty(el, "clientHeight", { configurable: true, get: () => 200 });
    el.scrollTop = 800;
    fireEvent.scroll(el);
    height = 1400;
    await act(() => sleep(1100));
    await screen.findByText("second");
    expect(el.scrollTop).toBe(1400);
  }, 6000);

  test("a <script> in a message renders as text, never as an element", async () => {
    const evil = "hi <script>window.__pwned = 1</script> <img src=x onerror=alert(1)>";
    const { api } = scripted([page([text("e", evil)])]);
    render(<ChatView lane="w1" api={api} />);
    await waitFor(() => expect(rowFor("e")).toBeTruthy());
    expect(document.querySelector(".chat script")).toBeNull();
    expect(document.querySelector(".chat img")).toBeNull();
    expect(rowFor("e").textContent).toContain("<script>window.__pwned = 1</script>");
    expect((globalThis as Record<string, unknown>).__pwned).toBeUndefined();
  });

  test("a lane with no transcript says so", async () => {
    const { api } = scripted([page([], { source: null, sessionId: null, cursor: null })]);
    render(<ChatView lane="w1" api={api} />);
    expect(await screen.findByText("No transcript for this lane.")).toBeTruthy();
  });

  test("a transcript error shows a line and the next good page clears it", async () => {
    let n = 0;
    const api: Api = {
      ...createMockApi(),
      transcript: async () => {
        if (n++ === 0) throw new Error("http_500");
        return page([text("ok", "back")]);
      },
    };
    render(<ChatView lane="w1" api={api} />);
    expect(await screen.findByText(/transcript: http_500/)).toBeTruthy();
    await act(() => sleep(1100));
    await screen.findByText("back");
    expect(screen.queryByText(/transcript: http_500/)).toBeNull();
  }, 6000);
});

describe("Markdown", () => {
  test("headings, lists, fenced code, bold and links; unsafe link schemes stay text", () => {
    const md = "# Title\n\n- one **bold**\n- two\n\n```py\nx = '<b>'\n```\n\n[ok](https://example.com) [bad](javascript:alert(1))";
    const { container } = render(<Markdown text={md} />);
    expect(container.querySelector("h3")?.textContent).toBe("Title");
    expect(container.querySelectorAll("ul li").length).toBe(2);
    expect(container.querySelector("strong")?.textContent).toBe("bold");
    expect(container.querySelector("pre code")?.textContent).toBe("x = '<b>'");
    expect(container.querySelector("b")).toBeNull();
    const links = container.querySelectorAll("a");
    expect(links.length).toBe(1);
    expect(links[0].getAttribute("href")).toBe("https://example.com");
    expect(container.textContent).toContain("[bad](javascript:alert(1))");
  });

  test("stars around spaced globs stay literal", () => {
    const { container } = render(<Markdown text={"edit src/*.tsx and src/*.ts files"} />);
    expect(container.querySelector("em")).toBeNull();
    expect(container.textContent).toBe("edit src/*.tsx and src/*.ts files");
    const { container: c2 } = render(<Markdown text={"an *italic* word"} />);
    expect(c2.querySelector("em")?.textContent).toBe("italic");
  });

  test("a block quote and an ordered list", () => {
    const { container } = render(<Markdown text={"> quoted\n> more\n\n1. a\n2. b"} />);
    expect(container.querySelector("blockquote")?.textContent).toContain("quoted");
    expect(container.querySelectorAll("ol li").length).toBe(2);
  });
});
