import { afterEach, expect, test } from "bun:test";
import { cleanup, render, waitFor } from "@testing-library/react";
import { createApi, isUnsupported, type Api } from "../api/client";
import { createMockApi } from "../api/mock";
import { ApiError, type CallsState, type DecideCard, type TextCard } from "../api/types";
import { recordingApi } from "../compose/fakeApi";
import { Home, withAllow } from "./Home";
import { mergePage } from "./mergePage";
import { ageOf, panelProps } from "./useRoute";

afterEach(cleanup);
const noop = () => {};

async function show(over: Partial<Api> = {}) {
  const { api, seen } = recordingApi(over);
  const [lanes, calls] = [await createMockApi().lanes(), await createMockApi().calls()];
  const ui = render(
    <Home api={api} lanes={lanes} calls={calls} text="" onText={noop} onHold={noop} onOpenTab={noop} onReloadCalls={noop} />,
  );
  return { ui, seen };
}

const text = (id: string, at: string, t = id): TextCard => ({ id, type: "text", at, role: "user", text: t });

test("every panel is on the screen with the verb that prints the same thing", async () => {
  const { ui } = await show();
  await waitFor(() => expect(ui.container.textContent).toContain("fleet desk-view"));
  const cmds = [...ui.container.querySelectorAll(".panel-cmd")].map((e) => e.textContent);
  for (const c of ["fleet decisions lr", "fleet desk-view", "fleet lane-view", "fleet burn", "fleet outbox ll", "fleet decisions recent", "fleet relay messages"]) {
    expect(cmds).toContain(c);
  }
});

test("the chat is asked for news after the first page's cursor", async () => {
  const first = await createMockApi().decideChat();
  const { seen } = await show();
  await waitFor(() => expect(seen.filter((s) => s.fn === "decideChat").length).toBeGreaterThan(1), { timeout: 4000 });
  expect(seen.filter((s) => s.fn === "decideChat").slice(0, 2).map((s) => s.args[0])).toEqual([{}, { after: first.cursor }]);
});

test("an older hub's missing routes leave the screen up", async () => {
  const gone = () => Promise.reject(new ApiError(404, "not_found", "/burn"));
  const { ui, seen } = await show({ burn: gone, outbox: gone, decisionsRecent: gone, relayMessages: gone, decideChat: gone, desks: gone });
  await waitFor(() => expect(seen.some((s) => s.fn === "relayMessages")).toBe(true));
  expect([...ui.container.querySelectorAll(".panel")].map((e) => e.getAttribute("aria-label"))).toEqual([
    "Decisions", "Answered", "Snoozed", "Drafts", "Desks", "Lanes", "Tokens", "Wire",
  ]);
  expect(ui.container.querySelector('[data-desk="ROUTE"]')).not.toBeNull(); // from the lanes list
});

test("only a missing route counts as unsupported", () => {
  expect(isUnsupported(new ApiError(404, "not_found"))).toBe(true);
  expect(isUnsupported(new ApiError(501, "not_implemented"))).toBe(true);
  expect(isUnsupported(new ApiError(503, "source_failed"))).toBe(false);
  expect(isUnsupported(new Error("offline"))).toBe(false);
});

test("mergePage upserts by id in time order and hands the same array back when nothing changed", () => {
  const a = text("a", "2026-11-30T10:00:00Z");
  const b = text("b", "2026-11-30T11:00:00Z");
  const list: DecideCard[] = mergePage([], { reset: false, cards: [b], patches: [] });
  const both = mergePage(list, { reset: false, cards: [a], patches: [] });
  expect(both.map((c) => c.id)).toEqual(["a", "b"]);
  expect(mergePage(both, { reset: false, cards: [{ ...a }], patches: [] })).toBe(both);
  const patched = mergePage(both, { reset: false, cards: [], patches: [text("b", b.at, "new")] });
  expect((patched[1] as TextCard).text).toBe("new");
  expect(mergePage(both, { reset: false, cards: [], patches: [text("z", a.at)] })).toBe(both); // not loaded: skipped
  expect(mergePage(both, { reset: true, cards: [b], patches: [] }).map((c) => c.id)).toEqual(["b"]);
});

test("a page from before goes in front of cards with the same time", () => {
  const at = "2026-11-30T10:00:00Z";
  const list = mergePage([], { reset: false, cards: [text("m/1", at)], patches: [] });
  expect(mergePage(list, { reset: false, cards: [text("m/0", at)], patches: [] }, true).map((c) => c.id)).toEqual(["m/0", "m/1"]);
});

test("the age counts from `at`, and is null when unknown", () => {
  const now = Date.parse("2026-11-30T10:01:00Z");
  expect(ageOf("2026-11-30T10:00:00Z", now)).toBe(60);
  expect(ageOf(null, now)).toBeNull();
  const p = panelProps({ data: { at: null, error: "read failed" }, error: null, unsupported: false }, now);
  expect(p).toEqual({ data: { at: null, error: "read failed" }, error: "read failed", unsupported: false, ageS: null });
});

test("the client keeps one cached page per route, and only answers a 304 for the same URL", async () => {
  const urls: [string, string | null][] = [];
  const api = createApi("http://h", "t", async (url, init) => {
    const inm = new Headers(init?.headers).get("If-None-Match");
    urls.push([url, inm]);
    if (inm) return new Response(null, { status: 304 });
    return new Response(JSON.stringify({ url }), { status: 200, headers: { ETag: '"1"' } });
  });
  await api.decideChat({ after: "s:1" });
  await api.decideChat({ after: "s:2" });
  const again = await api.decideChat({ after: "s:2" });
  expect(urls.map((u) => u[1])).toEqual([null, null, '"1"']);
  expect(again as unknown).toEqual({ url: "http://h/api/v1/decide/chat?after=s%3A2" });
});

test("a live chat card takes `allow` from the calls list; an answered one and an unknown one stay as they are", () => {
  const card = (call: string, live: boolean) => ({ id: "c" + call, type: "call", call, live }) as unknown as DecideCard;
  const cards = [card("Q1", true), card("Q2", false), card("Q3", true)];
  const calls = { calls: [{ id: "Q1", allow: ["reply"] }, { id: "Q2", allow: ["reply"] }] } as unknown as CallsState;
  const out = withAllow(cards, calls) as { allow?: string[] }[];
  expect(out.map((c) => c.allow)).toEqual([["reply"], undefined, undefined]);
  expect(withAllow(cards, null)).toEqual(cards);
});
