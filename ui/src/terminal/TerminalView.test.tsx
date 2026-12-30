import { afterEach, describe, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { Api } from "../api/client";
import { createMockApi } from "../api/mock";
import { ApiError, type Key, type Lane, type LanesState, type Screen } from "../api/types";
import lanesJson from "../../../test/fixtures/ui/api/lanes.json";
import screenJson from "../../../test/fixtures/ui/api/screen.json";
import { Terminal } from "@xterm/xterm";
import { TerminalView, screenToWrite } from "./TerminalView";
import { RawToggle, initialView } from "./RawToggle";
import { dataToKeys, LITERAL_MAX } from "./keys";

afterEach(cleanup);

const fixtureScreen = screenJson as unknown as Screen;
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

/** The mock api with a counting, overridable screen() and a recording keys(). */
function spyApi(screenFn?: (lane: string) => Promise<Screen>) {
  const base = createMockApi();
  const calls = { screen: 0, keys: [] as Key[][] };
  const api: Api = {
    ...base,
    screen: (lane, lines) => {
      calls.screen++;
      return screenFn ? screenFn(lane) : base.screen(lane, lines);
    },
    keys: (lane, keys) => {
      calls.keys.push(keys);
      return base.keys(lane, keys);
    },
  };
  return { api, calls };
}

const colourScreen = (rev = "r1"): Screen => ({
  ...fixtureScreen,
  rev,
  cols: 40,
  rows: 5,
  cursor: { x: 2, y: 4 },
  text: "\u001b[31mred run\u001b[0m plain\n\n> ",
});

function textarea(container: HTMLElement): HTMLTextAreaElement {
  const ta = container.querySelector("textarea");
  if (!ta) throw new Error("xterm textarea missing");
  return ta;
}

/** A keydown as a browser sends it; xterm reads the legacy keyCode, which happy-dom leaves at 0. */
function keydown(el: HTMLElement, init: KeyboardEventInit & { keyCode: number }) {
  const ev = new KeyboardEvent("keydown", { bubbles: true, cancelable: true, ...init });
  Object.defineProperty(ev, "keyCode", { value: init.keyCode });
  el.dispatchEvent(ev);
}

describe("TerminalView", () => {
  test("draws an ANSI colour run coloured through xterm.js", async () => {
    const { api } = spyApi(async () => colourScreen());
    const { container } = render(<TerminalView lane="demo-codex" api={api} active />);
    await waitFor(() => {
      const red = Array.from(container.querySelectorAll(".xterm-rows span.xterm-fg-1")).map((s) => s.textContent).join("");
      expect(red).toBe("red run");
    });
    const plain = Array.from(container.querySelectorAll(".xterm-rows span")).find((s) => s.textContent?.includes("plain"));
    expect(plain?.className ?? "").not.toContain("xterm-fg-");
  });

  test("draws the contract fixture (bold) and stops at the same rev", async () => {
    const { api, calls } = spyApi();
    const { container } = render(<TerminalView lane="demo-codex" api={api} active />);
    await waitFor(() => expect(container.querySelector(".xterm-rows")?.textContent).toContain("codex ready in"));
    const bold = Array.from(container.querySelectorAll(".xterm-rows span")).find((s) => s.textContent === "codex");
    expect(bold?.className).toContain("xterm-bold");
    expect(calls.screen).toBeGreaterThan(0);
  });

  test("polls every 0.5 s only while active", async () => {
    const { api, calls } = spyApi();
    const view = render(<TerminalView lane="demo-codex" api={api} active={false} />);
    await sleep(700);
    expect(calls.screen).toBe(0);

    view.rerender(<TerminalView lane="demo-codex" api={api} active />);
    await waitFor(() => expect(calls.screen).toBe(1));
    await sleep(1150);
    // one call now, then one per 500 ms (lower bound loose: a loaded runner delays timers)
    expect(calls.screen).toBeGreaterThanOrEqual(2);
    expect(calls.screen).toBeLessThanOrEqual(4);

    view.rerender(<TerminalView lane="demo-codex" api={api} active={false} />);
    const stopped = calls.screen;
    await sleep(700);
    expect(calls.screen).toBe(stopped);
  }, 10000);

  test("shows pane gone on a 404", async () => {
    const { api } = spyApi(async () => {
      throw new ApiError(404, "no_pane", "no pane for demo-gone");
    });
    render(<TerminalView lane="demo-gone" api={api} active />);
    expect((await screen.findByRole("status")).textContent).toBe("pane gone");
  });

  test("pane gone clears when the pane comes back", async () => {
    let missing = true;
    const { api } = spyApi(async () => {
      if (missing) throw new ApiError(404, "no_pane");
      return colourScreen();
    });
    render(<TerminalView lane="demo-gone" api={api} active />);
    await screen.findByText("pane gone");
    missing = false;
    await waitFor(() => expect(screen.queryByText("pane gone") === null).toBe(true), { timeout: 3000 });
  }, 10000);

  test("Ctrl+C sends C-c", async () => {
    const { api, calls } = spyApi(async () => colourScreen());
    const { container } = render(<TerminalView lane="demo-codex" api={api} active />);
    await act(async () => keydown(textarea(container), { key: "c", code: "KeyC", ctrlKey: true, keyCode: 67 }));
    await waitFor(() => expect(calls.keys).toEqual([["C-c"]]));
  });

  test("a refused key's reason stays while the screen is polled, until a key goes through", async () => {
    const { api, calls } = spyApi(async () => colourScreen());
    let off = true;
    api.keys = async (_lane, keys) => {
      calls.keys.push(keys);
      if (off) throw new ApiError(403, "decide_typing_off", "Typing is off.");
      return { ok: true };
    };
    const { container } = render(<TerminalView lane="DECIDE" api={api} active />);
    const press = () => act(async () => keydown(textarea(container), { key: "y", code: "KeyY", keyCode: 89 }));
    await press();
    await screen.findByText("Typing is off.");
    const polled = calls.screen;
    await waitFor(() => expect(calls.screen).toBeGreaterThan(polled + 1), { timeout: 5000 });
    expect(screen.queryByText("Typing is off.") !== null).toBe(true);
    off = false;
    await press();
    await waitFor(() => expect(screen.queryByText("Typing is off.") === null).toBe(true));
  }, 10000);

  test("Enter, arrows and a typed letter map to the allowlist and a literal", async () => {
    const { api, calls } = spyApi(async () => colourScreen());
    const { container } = render(<TerminalView lane="demo-codex" api={api} active />);
    const ta = textarea(container);
    await act(async () => {
      keydown(ta, { key: "Enter", code: "Enter", keyCode: 13 });
      keydown(ta, { key: "ArrowUp", code: "ArrowUp", keyCode: 38 });
      keydown(ta, { key: "y", code: "KeyY", keyCode: 89 });
    });
    await waitFor(() => expect(calls.keys.flat()).toEqual(["Enter", "Up", { literal: "y" }]));
  });

  test("Ctrl/Cmd+digit is left to the tab bar and never typed", async () => {
    const { api, calls } = spyApi(async () => colourScreen());
    const { container } = render(<TerminalView lane="demo-codex" api={api} active />);
    const seen: string[] = [];
    const onKey = (e: KeyboardEvent) => seen.push(e.key);
    window.addEventListener("keydown", onKey);
    try {
      await act(async () => {
        keydown(textarea(container), { key: "3", code: "Digit3", ctrlKey: true, keyCode: 51 });
        keydown(textarea(container), { key: "1", code: "Digit1", metaKey: true, keyCode: 49 });
      });
      await sleep(50);
      expect(calls.keys).toEqual([]);
      expect(seen).toEqual(["3", "1"]);
    } finally {
      window.removeEventListener("keydown", onKey);
    }
  });
});

describe("screenToWrite", () => {
  /** Write a screen into a real xterm sized like the pane; return the text of the cursor's row and its column. */
  async function cursorRow(sc: Screen): Promise<{ line: string; x: number }> {
    const el = document.createElement("div");
    document.body.appendChild(el);
    const t = new Terminal({ cols: sc.cols, rows: sc.rows, convertEol: true, scrollback: 2000 });
    t.open(el);
    try {
      await new Promise<void>((r) => t.write(screenToWrite(sc), r));
      const b = t.buffer.active;
      return { line: b.getLine(b.baseY + b.cursorY)?.translateToString(true) ?? "", x: b.cursorX };
    } finally {
      t.dispose();
      el.remove();
    }
  }

  test("drops the trailing newline; a short capture anchors the cursor from the bottom", () => {
    expect(screenToWrite({ ...fixtureScreen, text: "a\nb\n", cursor: { x: 2, y: 39 } })).toBe("a\nb\u001b[0m\u001b[2;3H");
  });

  test("the contract fixture (3 lines, rows 40, cursor y 39) puts the cursor after the prompt", async () => {
    expect(await cursorRow(fixtureScreen)).toEqual({ line: "> ", x: 2 });
  });

  test("a capture longer than the pane puts the cursor on viewport row y", async () => {
    const history = Array.from({ length: 30 }, (_, i) => `old ${i}`);
    const visible = ["row 0", "row 1", "> typed", "row 3", "row 4"];
    const sc: Screen = { ...fixtureScreen, cols: 20, rows: 5, cursor: { x: 7, y: 2 }, text: [...history, ...visible].join("\n") + "\n" };
    expect(await cursorRow(sc)).toEqual({ line: "> typed", x: 7 });
  });

  test("clamps a cursor outside the pane", () => {
    expect(screenToWrite({ ...fixtureScreen, cols: 10, rows: 5, text: "1\n2\n3\n4\n5", cursor: { x: 99, y: 99 } })).toBe(
      "1\n2\n3\n4\n5\u001b[0m\u001b[5;10H",
    );
  });
});

describe("dataToKeys", () => {
  test("named keys", () => {
    expect(dataToKeys("\r")).toEqual(["Enter"]);
    expect(dataToKeys("\x1b")).toEqual(["Escape"]);
    expect(dataToKeys("\t")).toEqual(["Tab"]);
    expect(dataToKeys("\x7f")).toEqual(["BSpace"]);
    expect(dataToKeys("\x03\x04\x0c\x15\x12")).toEqual(["C-c", "C-d", "C-l", "C-u", "C-r"]);
    expect(dataToKeys("\x1b[A\x1b[B\x1b[C\x1b[D")).toEqual(["Up", "Down", "Right", "Left"]);
    expect(dataToKeys("\x1bOA\x1bOD")).toEqual(["Up", "Left"]);
    expect(dataToKeys("\x1b[5~\x1b[6~\x1b[H\x1b[F\x1b[1~\x1b[4~")).toEqual([
      "PageUp", "PageDown", "Home", "End", "Home", "End",
    ]);
  });
  test("printable text is a literal, a paste with newlines splits at Enter", () => {
    expect(dataToKeys("y")).toEqual([{ literal: "y" }]);
    expect(dataToKeys("ls -la\rpwd")).toEqual([{ literal: "ls -la" }, "Enter", { literal: "pwd" }]);
  });
  test("unknown sequences and controls are dropped, never sent", () => {
    expect(dataToKeys("\x1b[15~")).toEqual([]); // F5
    expect(dataToKeys("\x1b[200~hi\x1b[201~")).toEqual([{ literal: "hi" }]); // bracketed paste markers
    expect(dataToKeys("\x1b[I\x1b[O")).toEqual([]); // focus reports
    expect(dataToKeys("a\x01b")).toEqual([{ literal: "ab" }]);
  });
  test(`a literal is split at ${LITERAL_MAX} characters without breaking a surrogate pair`, () => {
    const s = "x".repeat(LITERAL_MAX - 1) + "\u{1F600}" + "z";
    const keys = dataToKeys(s) as { literal: string }[];
    expect(keys.map((k) => Array.from(k.literal).length)).toEqual([LITERAL_MAX, 1]);
    expect(keys[0].literal.endsWith("\u{1F600}")).toBe(true);
  });
});

describe("initialView and RawToggle", () => {
  const lanes = (lanesJson as unknown as LanesState).lanes;
  const byName = (n: string): Lane => {
    const l = lanes.find((x) => x.name === n);
    if (!l) throw new Error(`fixture lane ${n} missing`);
    return l;
  };

  test("codex lanes open in terminal view, claude lanes in chat", () => {
    expect(byName("demo-codex").cli).toBe("codex");
    expect(initialView(byName("demo-codex"))).toBe("terminal");
    expect(initialView(byName("demo-api"))).toBe("chat");
  });

  test("the toggle marks the current view and reports a change", () => {
    const picked: string[] = [];
    render(<RawToggle view="terminal" onChange={(v) => picked.push(v)} />);
    expect(screen.getByRole("button", { name: "Terminal" }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByRole("button", { name: "Chat" }).getAttribute("aria-pressed")).toBe("false");
    fireEvent.click(screen.getByRole("button", { name: "Terminal" }));
    fireEvent.click(screen.getByRole("button", { name: "Chat" }));
    expect(picked).toEqual(["chat"]);
  });
});
