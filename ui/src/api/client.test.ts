import { describe, expect, test } from "bun:test";
import { createApi, tokenFromPage, poll, type FetchLike } from "./client";
import { ApiError } from "./types";

type Seen = { url: string; init?: RequestInit };

function fakeFetch(responses: Response[]): { fetch: FetchLike; seen: Seen[] } {
  const seen: Seen[] = [];
  return {
    seen,
    fetch: async (url, init) => {
      seen.push({ url, init });
      const r = responses.shift();
      if (!r) throw new Error("no more fake responses");
      return r;
    },
  };
}

const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });

const header = (s: Seen, name: string) => (s.init?.headers as Record<string, string> | undefined)?.[name];

describe("createApi", () => {
  test("sends X-Fleet-Token on GET and POST", async () => {
    const f = fakeFetch([json({ ok: true, api: 1, hub: "fleet-ui", kit: "0", features: [] }), json({ ok: true, detail: "typed" })]);
    const api = createApi("http://127.0.0.1:7343/", "tok123", f.fetch);
    await api.health();
    const r = await api.input("demo-api", "hi", true);
    expect(r.ok).toBe(true);
    expect(f.seen[0]!.url).toBe("http://127.0.0.1:7343/api/v1/health");
    expect(header(f.seen[0]!, "X-Fleet-Token")).toBe("tok123");
    expect(f.seen[1]!.url).toBe("http://127.0.0.1:7343/api/v1/lanes/demo-api/input");
    expect(f.seen[1]!.init?.method).toBe("POST");
    expect(header(f.seen[1]!, "X-Fleet-Token")).toBe("tok123");
    expect(JSON.parse(String(f.seen[1]!.init?.body))).toEqual({ text: "hi", submit: true });
  });

  test("#985: the call buttons use the older page's routes, with the token", async () => {
    const ok = () => json({ ok: true });
    const f = fakeFetch([ok(), ok(), ok(), ok(), ok(), ok()]);
    const api = createApi("http://127.0.0.1:7343/", "tok123", f.fetch);
    await api.snooze("Q1", "1d");
    await api.retryRelay("Q1");
    await api.refreshAll();
    await api.refreshResults();
    await api.refreshChoose("Q1", "B");
    await api.refreshConfirm("Q1");
    const at = "http://127.0.0.1:7343/decide/api";
    expect(f.seen.map((s) => [s.init?.method ?? "GET", s.url, s.init?.body ? JSON.parse(String(s.init.body)) : null])).toEqual([
      ["POST", `${at}/snooze`, { id: "Q1", when: "1d" }],
      ["POST", `${at}/retry`, { id: "Q1" }],
      ["POST", `${at}/refresh`, {}],
      ["GET", `${at}/refresh`, null],
      ["POST", `${at}/refresh/choose`, { id: "Q1", choice: "B" }],
      ["POST", `${at}/refresh/confirm`, { id: "Q1" }],
    ]);
    expect(f.seen.every((s) => header(s, "X-Fleet-Token") === "tok123")).toBe(true);
  });

  test("#1069: a topic's snooze names its calls, and a bring-back the snooze it saw, with the token", async () => {
    const f = fakeFetch([json({ ok: true }), json({ ok: true })]);
    const api = createApi("http://127.0.0.1:7343/", "tok123", f.fetch);
    await api.snoozeTopic("docs", ["Q1", "Q2"], "mon 9am");
    await api.unsnooze("Q3", "t3");
    const at = "http://127.0.0.1:7343/decide/api";
    expect(f.seen.map((s) => [s.init?.method, s.url, JSON.parse(String(s.init!.body))])).toEqual([
      ["POST", `${at}/snooze`, { topic: "docs", ids: ["Q1", "Q2"], when: "mon 9am" }],
      ["POST", `${at}/unsnooze`, { id: "Q3", token: "t3" }],
    ]);
    expect(f.seen.every((s) => header(s, "X-Fleet-Token") === "tok123")).toBe(true);
  });

  test("#1054: a draft's snooze posts to its own route, the id as one path part", async () => {
    const f = fakeFetch([json({ ok: true, id: "a:b", snoozedUntil: "2026-12-02T14:02:00Z" })]);
    await createApi("http://127.0.0.1:7343/", "tok123", f.fetch).snoozeDraft("a:b", "1d");
    expect(f.seen.map((s) => [s.init?.method, s.url, JSON.parse(String(s.init?.body))])).toEqual([
      ["POST", "http://127.0.0.1:7343/api/v1/outbox/a%3Ab/snooze", { when: "1d" }],
    ]);
  });

  test("a 304 returns the cached body and sends If-None-Match", async () => {
    const body = { rev: "r1", desks: {}, lanes: [] };
    const f = fakeFetch([json(body, 200, { ETag: '"r1"' }), new Response(null, { status: 304 })]);
    const api = createApi("", "t", f.fetch);
    const first = await api.lanes();
    const second = await api.lanes();
    expect(header(f.seen[0]!, "If-None-Match")).toBeUndefined();
    expect(header(f.seen[1]!, "If-None-Match")).toBe('"r1"');
    expect(second).toEqual(first);
    expect(second.rev).toBe("r1");
  });

  test("errors map to ApiError with status, error and detail", async () => {
    const f = fakeFetch([json({ error: "busy", detail: "the input box holds text" }, 409), new Response("nope", { status: 500 })]);
    const api = createApi("", "t", f.fetch);
    const e1 = await api.input("demo-api", "x", true).catch((e: unknown) => e);
    expect(e1).toBeInstanceOf(ApiError);
    expect((e1 as ApiError).status).toBe(409);
    expect((e1 as ApiError).error).toBe("busy");
    expect((e1 as ApiError).detail).toBe("the input box holds text");
    const e2 = await api.calls().catch((e: unknown) => e);
    expect(e2).toBeInstanceOf(ApiError);
    expect((e2 as ApiError).status).toBe(500);
    expect((e2 as ApiError).error).toBe("http_500");
  });

  test("a 403 from a bad token is an ApiError forbidden", async () => {
    const f = fakeFetch([json({ error: "forbidden" }, 403)]);
    const e = await createApi("", "bad", f.fetch).auth().catch((x: unknown) => x);
    expect((e as ApiError).status).toBe(403);
    expect((e as ApiError).error).toBe("forbidden");
  });
});

describe("tokenFromPage", () => {
  test("reads the injected meta tag, null without one", () => {
    document.head.innerHTML = "";
    expect(tokenFromPage()).toBeNull();
    document.head.innerHTML = '<meta name="fleet-token" content="abc">';
    expect(tokenFromPage()).toBe("abc");
    document.head.innerHTML = "";
  });
});

describe("poll", () => {
  test("calls now, repeats, and stops", async () => {
    let n = 0;
    const got: number[] = [];
    const stop = poll(async () => ++n, 5, (v) => got.push(v));
    await new Promise((r) => setTimeout(r, 40));
    stop();
    const after = got.length;
    await new Promise((r) => setTimeout(r, 30));
    expect(after).toBeGreaterThanOrEqual(2);
    expect(got.length).toBe(after);
    expect(got[0]).toBe(1);
  });
});
