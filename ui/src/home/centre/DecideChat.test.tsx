import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { ApiError, type AnswerBody, type CallCard, type DecideCard, type InputResult } from "../../api/types";
import { resetAnswers } from "../answers";
import { DecideChat, PAGE } from "./DecideChat";
import { call, chart, everyKind, text } from "./fixtures";

beforeEach(resetAnswers);
afterEach(cleanup);

const ok = (): Promise<InputResult> => Promise.resolve({ ok: true, typed: "118b" });
type Props = Parameters<typeof DecideChat>[0];
const ui = (p: Partial<Props> = {}) => <DecideChat desk="DECIDE" cards={everyKind} working={null} onAnswer={ok} {...p} />;
const many = (n: number, from = 0): DecideCard[] => Array.from({ length: n }, (_, i) => text(`m${from + i}`, from + i, `line ${from + i}`));
const row = (id: string) => document.querySelector(`[data-id="${id}"]`) as HTMLElement;
const shown = () => Array.from(document.querySelectorAll("[data-id]")).map((e) => e.getAttribute("data-id") as string);

/** The test DOM has no layout: every card is `h` px tall and the chat box is 200 px high. */
function layout(heights: (id: string) => number = () => 50) {
  const box = screen.getByTestId("decide-scroll");
  const rows = () => Array.from(box.querySelectorAll<HTMLElement>("[data-id]"));
  const top = (el: Element) => {
    let y = 0;
    for (const r of rows()) {
      if (r === el) return y;
      y += heights(r.getAttribute("data-id") as string);
    }
    return y;
  };
  let pos = 0;
  const full = () => rows().reduce((y, r) => y + heights(r.getAttribute("data-id") as string), 0);
  Object.defineProperty(box, "clientHeight", { configurable: true, get: () => 200 });
  Object.defineProperty(box, "scrollHeight", { configurable: true, get: full });
  Object.defineProperty(box, "scrollTop", {
    configurable: true,
    get: () => pos,
    set: (v: number) => (pos = Math.max(0, Math.min(v, full() - 200))),
  });
  const proto = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "offsetTop");
  Object.defineProperty(HTMLElement.prototype, "offsetTop", { configurable: true, get(this: HTMLElement) { return top(this); } });
  restore = () => (proto ? Object.defineProperty(HTMLElement.prototype, "offsetTop", proto) : undefined);
  return {
    box,
    scrollTo: (y: number) => {
      box.scrollTop = y;
      fireEvent.scroll(box);
    },
    /** where a card sits inside the box */
    seen: (id: string) => top(row(id)) - pos,
    atBottom: () => pos === full() - 200,
  };
}
let restore: () => void = () => {};
afterEach(() => restore());

describe("every card kind", () => {
  test("user words are a bubble; desk text renders as Markdown", () => {
    render(ui());
    expect(row("u1").classList.contains("dc-user")).toBe(true);
    expect(within(row("a1")).getByText("lowest").tagName).toBe("EM");
  });

  test("a table has column heads, row heads and its alignment", () => {
    render(ui());
    const t = within(row("t1"));
    expect(t.getAllByRole("columnheader").map((e) => e.textContent)).toEqual(["Window", "Traffic"]);
    expect(t.getAllByRole("rowheader").map((e) => e.textContent)).toEqual(["Friday", "Monday"]);
    expect(t.getByText("Low").style.textAlign).toBe("right");
  });

  test("a chart has bars for the eye and a text table for a screen reader", () => {
    render(ui());
    const bars = row("c1").querySelectorAll<HTMLElement>(".dc-bar");
    expect(Array.from(bars).map((b) => b.style.height)).toEqual(["100%", "25%"]);
    expect(bars[0].closest('[aria-hidden="true"]')).not.toBeNull();
    const t = within(within(row("c1")).getByRole("table", { name: /Tokens per dry run/ }));
    expect(t.getAllByRole("row").map((r) => r.textContent)).toContain("run 11,200");
    expect(row("c1").textContent).toContain("tokens");
  });

  test("a chart of zeros or a negative value draws no broken bar", () => {
    const c = { ...chart, bars: [{ label: "x", value: 0 }, { label: "y", value: -4 }] };
    render(ui({ cards: [c] }));
    const bars = row("c1").querySelectorAll<HTMLElement>(".dc-bar");
    expect(Array.from(bars).map((b) => b.style.height)).toEqual(["0%", "0%"]);
  });

  test("raw HTML and a javascript: link stay plain text", () => {
    render(ui({ cards: [text("x", 1, '<img src=x onerror="boom()"> [go](javascript:boom())')] }));
    expect(document.querySelector("img, a")).toBeNull();
    expect(row("x").textContent).toContain("<img src=x");
  });

  test("the working line shows while the desk works and goes when it is idle or not known", () => {
    const { rerender } = render(ui({ working: true }));
    expect(screen.getByText("DECIDE is working")).toBeTruthy();
    for (const working of [false, null]) {
      rerender(ui({ working }));
      expect(screen.queryByText("DECIDE is working")).toBeNull();
    }
  });

  test("an empty chat and a hub error each say so", () => {
    render(ui({ cards: [], error: "this hub has no chat route" }));
    expect(screen.getByText("No messages yet.")).toBeTruthy();
    expect(screen.getByText("this hub has no chat route")).toBeTruthy();
  });
});

describe("the answer card", () => {
  const rec = () => screen.getByRole("button", { name: /Monday/ }) as HTMLButtonElement;

  test("the rec comes first and filled, by its flag and not its position", () => {
    render(ui());
    const buttons = within(row("card-118")).getAllByRole("button");
    expect(buttons.map((b) => b.textContent)).toEqual(["Monday · recommended", "Friday"]);
    expect(buttons[0].classList.contains("dc-rec")).toBe(true);
  });

  test("a click hands over the card as shown, once, and stays locked after it was typed", async () => {
    const got: [CallCard, AnswerBody][] = [];
    const cards = [call()];
    render(ui({ cards, onAnswer: (c, l) => (got.push([c, l]), ok()) }));
    fireEvent.click(rec());
    fireEvent.click(rec());
    await screen.findByText("typed 118b");
    fireEvent.click(rec());
    expect(got.length).toBe(1);
    expect(got[0][0]).toBe(cards[0] as CallCard);
    expect(got[0][1]).toEqual({ letter: "b" });
  });

  test("the lock holds when the chat is closed and opened again mid-answer", async () => {
    let n = 0;
    let done: (r: InputResult) => void = () => {};
    const onAnswer = () => (n++, new Promise<InputResult>((r) => (done = r)));
    const first = render(ui({ onAnswer }));
    fireEvent.click(rec());
    first.unmount();
    render(ui({ onAnswer }));
    fireEvent.click(rec());
    expect(n).toBe(1);
    done({ ok: true, typed: "118b" });
    await screen.findByText("typed 118b");
  });

  test("a refused answer says why, is not retried, and the changed card can be answered", async () => {
    let n = 0;
    const onAnswer = () => (n++, Promise.reject(new ApiError(409, "stale_version", "the call changed, read it again")));
    const { rerender } = render(ui({ onAnswer }));
    fireEvent.click(rec());
    await screen.findByText("the call changed, read it again");
    expect(n).toBe(1);
    rerender(ui({ cards: [call({ version: "v2", question: "Which window now?" })], onAnswer }));
    expect(screen.queryByText("the call changed, read it again")).toBeNull();
    expect(rec().disabled).toBe(false);
  });

  test("no reply from the hub keeps the buttons locked, since the answer may have been typed", async () => {
    render(ui({ onAnswer: () => Promise.reject(new TypeError("Load failed")) }));
    fireEvent.click(rec());
    await screen.findByText(/may have been typed/);
    expect(rec().disabled).toBe(true);
  });

  test("a desk that did not react to Enter keeps the buttons locked too (#998)", async () => {
    let n = 0;
    const said = "DECIDE did not react to Enter, so this may or may not have been sent.";
    render(ui({ onAnswer: () => (n++, Promise.reject(new ApiError(409, "unsure", said))) }));
    fireEvent.click(rec());
    await screen.findByText(said);
    expect(rec().disabled).toBe(true);
    fireEvent.click(rec());
    expect(n).toBe(1);
  });

  test("a call with no version is never answered from here: the hub could not refuse a stale click", () => {
    for (const version of [undefined, null, ""]) {
      const sent: string[] = [];
      render(ui({ cards: [call({ version })], onAnswer: (c) => (sent.push(c.call), ok()) }));
      const buttons = within(screen.getByRole("region", { name: "Call Q118" })).getAllByRole("button");
      expect(buttons.length).toBe(2);
      for (const b of buttons) {
        expect((b as HTMLButtonElement).disabled).toBe(true);
        fireEvent.click(b);
      }
      expect(sent).toEqual([]);
      expect(screen.getByText(/can't be checked for changes/).textContent).toContain("118b");
      cleanup();
    }
  });

  test("markup in a call, a table or a chart stays plain text", () => {
    const bad = '<img src=x onerror="boom()">';
    const { container } = render(
      ui({
        cards: [
          call({ question: bad, from: bad, options: [{ letter: "a", text: bad, rec: true, downside: bad }] }),
          { id: "t9", type: "table", at: "2026-11-30T10:00:00Z", columns: [bad], align: [null], rows: [[bad]] },
          { id: "c9", type: "chart", at: "2026-11-30T10:00:00Z", kind: "bar", title: bad, unit: bad, bars: [{ label: bad, value: 1 }] },
        ],
      }),
    );
    expect(container.querySelector("img")).toBeNull();
    expect(container.textContent!.split(bad).length).toBeGreaterThan(8);
  });

  test("an answered call shows its answer and has no buttons", () => {
    render(ui({ cards: [call({ status: "answered", live: false, answer: "b" })] }));
    expect(within(row("card-118")).queryByRole("button")).toBeNull();
    expect(row("card-118").textContent).toContain("Answered: b) Monday");
  });

  test("the command is in the card for hover and focus, and the call's number is always there", () => {
    render(ui());
    expect(row("card-118").querySelector(".dc-cmd")!.textContent).toBe("fleet decisions pick Q118");
    expect(row("card-118").querySelector(".dc-id")!.textContent).toBe("Q118");
    expect(row("card-118").querySelector<HTMLElement>(".dc-head")!.tabIndex).toBe(0);
  });

  test("a name only machines use is not in the question; it stands next to the command", () => {
    render(ui({ cards: [call({ question: "bread#12 (box-7f3a): Keep the old timer sound?", status: "answered", live: false, answer: "b" })] }));
    expect(row("card-118").querySelector(".dc-question")!.textContent).toBe("bread#12: Keep the old timer sound?");
    expect(row("card-118").querySelector(".dc-cmd")!.textContent).toBe("box-7f3a · fleet decisions pick Q118");
  });
});

describe("scrolling", () => {
  test("new text is followed while the reader is at the bottom", () => {
    const { rerender } = render(ui({ cards: many(20) }));
    const l = layout();
    l.scrollTo(9999);
    rerender(ui({ cards: many(25) }));
    expect(l.atBottom()).toBe(true);
  });

  test("a reader who scrolled up keeps their place, and one button goes back down", () => {
    const { rerender } = render(ui({ cards: many(20) }));
    const l = layout();
    l.scrollTo(9999);
    l.scrollTo(300);
    rerender(ui({ cards: many(25) }));
    expect(l.box.scrollTop).toBe(300);
    fireEvent.click(screen.getByRole("button", { name: "Jump to latest" }));
    expect(l.atBottom()).toBe(true);
    expect(screen.queryByRole("button", { name: "Jump to latest" })).toBeNull();
  });

  test("a card above that changes height does not move the reader", () => {
    const cards = [call(), ...many(20, 10)];
    let tall = 50;
    const { rerender } = render(ui({ cards }));
    const l = layout((id) => (id === "card-118" ? tall : 50));
    l.scrollTo(9999);
    l.scrollTo(310);
    const before = l.seen("m16");
    tall = 20;
    rerender(ui({ cards: [call({ live: false, status: "answered", answer: "b" }), ...cards.slice(1)] }));
    expect(l.seen("m16")).toBe(before);
  });

  test("a long chat renders its last page only; older cards come on demand and hold the place", () => {
    render(ui({ cards: many(PAGE * 3) }));
    const l = layout();
    expect(shown().length).toBe(PAGE);
    l.scrollTo(9999);
    l.scrollTo(0);
    const first = shown()[0];
    fireEvent.click(screen.getByRole("button", { name: "Show older" }));
    expect(shown().length).toBe(PAGE * 2);
    expect(l.seen(first)).toBe(0);
    fireEvent.click(screen.getByRole("button", { name: "Show older" }));
    expect(shown()[0]).toBe("m0");
    expect(screen.queryByRole("button", { name: "Show older" })).toBeNull();
  });

  test("new cards never push out the ones a scrolled-up reader is on", () => {
    const { rerender } = render(ui({ cards: many(PAGE + 10) }));
    const l = layout();
    l.scrollTo(9999);
    l.scrollTo(0);
    const first = shown()[0];
    rerender(ui({ cards: many(PAGE * 4) }));
    expect(shown()[0]).toBe(first);
    expect(l.seen(first)).toBe(0);
  });

  test("a chat followed for hours does not grow without end", () => {
    const { rerender } = render(ui({ cards: many(PAGE) }));
    const l = layout();
    l.scrollTo(9999);
    for (let n = 1; n <= 10; n++) rerender(ui({ cards: many(PAGE + n * 40) }));
    expect(shown().length).toBeLessThanOrEqual(PAGE * 2);
    expect(shown().at(-1)).toBe(`m${PAGE + 399}`);
  });

  test("when the list is used up, Show older asks the parent, once at a time", async () => {
    let n = 0;
    let cards = many(10, 100);
    const onOlder = async () => {
      n++;
      await Promise.resolve();
      cards = [...many(10, 90), ...cards];
      view.rerender(ui({ cards, hasOlder: false, onOlder }));
    };
    const view = render(ui({ cards, hasOlder: true, onOlder }));
    const b = screen.getByRole("button", { name: "Show older" });
    fireEvent.click(b);
    fireEvent.click(b);
    await waitFor(() => expect(shown()[0]).toBe("m90"));
    expect(n).toBe(1);
  });
});

test("the top line fades only while there is chat above it", () => {
  render(ui({ cards: many(20) }));
  const l = layout();
  l.scrollTo(400);
  expect(l.box.hasAttribute("data-cut")).toBe(true);
  l.scrollTo(0);
  expect(l.box.hasAttribute("data-cut")).toBe(false);
});
