// The hub client (docs/ui/api-v1.md): the X-Fleet-Token header on every call, ETag/If-None-Match caching on GETs
// (a 304 returns the cached body), errors thrown as ApiError, and a small poll helper.
import {
  ApiError,
  type AnswerBody,
  type AuthState,
  type AutoBody,
  type AutoState,
  type CallsState,
  type Health,
  type InputResult,
  type Key,
  type LanesState,
  type RefreshState,
  type RetryResult,
  type Screen,
  type SnoozeResult,
  type TranscriptPage,
} from "./types";

export interface Api {
  health(): Promise<Health>;
  lanes(): Promise<LanesState>;
  transcript(lane: string, after?: string): Promise<TranscriptPage>;
  screen(lane: string, lines?: number): Promise<Screen>;
  input(lane: string, text: string, submit: boolean): Promise<InputResult>;
  keys(lane: string, keys: Key[]): Promise<InputResult>;
  calls(): Promise<CallsState>;
  answer(id: string, body: AnswerBody): Promise<InputResult>;
  /** #985: the older decisions page's own routes, so both pages leave the same state */
  snooze(id: string, when: string): Promise<SnoozeResult>;
  retryRelay(id: string): Promise<RetryResult>;
  refreshAll(): Promise<RefreshState>;
  refreshResults(): Promise<RefreshState>;
  refreshChoose(id: string, choice: "A" | "B"): Promise<unknown>;
  refreshConfirm(id: string): Promise<unknown>;
  auth(): Promise<AuthState>;
  tell(lane: string | null, text: string): Promise<InputResult>;
  auto(): Promise<AutoState>;
  setAuto(body: AutoBody): Promise<AutoState>;
}

export type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

/** The hub injects the token into /app/index.html as <meta name="fleet-token" content="...">. */
export function tokenFromPage(doc: Document | undefined = globalThis.document): string | null {
  const v = doc?.querySelector('meta[name="fleet-token"]')?.getAttribute("content");
  return v ? v : null;
}

const enc = encodeURIComponent;

export function createApi(base: string, token: string, fetchFn: FetchLike = (i, init) => fetch(i, init)): Api {
  const hub = base.replace(/\/+$/, "");
  const root = hub + "/api/v1";
  const desk = hub + "/decide/api";
  const cache = new Map<string, { etag: string; body: unknown }>();

  async function fail(res: Response): Promise<never> {
    let error = "http_" + res.status;
    let detail: string | undefined;
    try {
      const b = (await res.json()) as { error?: unknown; detail?: unknown };
      if (typeof b.error === "string") error = b.error;
      if (typeof b.detail === "string") detail = b.detail;
    } catch {
      // not a JSON body: keep http_<status>
    }
    throw new ApiError(res.status, error, detail);
  }

  async function get<T>(path: string, at = root): Promise<T> {
    const url = at + path;
    const headers: Record<string, string> = { "X-Fleet-Token": token };
    const hit = cache.get(url);
    if (hit) headers["If-None-Match"] = hit.etag;
    const res = await fetchFn(url, { method: "GET", headers });
    if (res.status === 304 && hit) return hit.body as T;
    if (!res.ok) return fail(res);
    const body = (await res.json()) as T;
    const etag = res.headers.get("ETag");
    if (etag) cache.set(url, { etag, body });
    else cache.delete(url);
    return body;
  }

  async function post<T>(path: string, body: unknown, at = root): Promise<T> {
    const res = await fetchFn(at + path, {
      method: "POST",
      headers: { "X-Fleet-Token": token, "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!res.ok) return fail(res);
    return (await res.json()) as T;
  }

  return {
    health: () => get("/health"),
    lanes: () => get("/lanes"),
    transcript: (lane, after) => get(`/lanes/${enc(lane)}/transcript` + (after ? `?after=${enc(after)}` : "")),
    screen: (lane, lines) => get(`/lanes/${enc(lane)}/screen` + (lines ? `?lines=${lines}` : "")),
    input: (lane, text, submit) => post(`/lanes/${enc(lane)}/input`, { text, submit }),
    keys: (lane, keys) => post(`/lanes/${enc(lane)}/keys`, { keys }),
    calls: () => get("/calls"),
    answer: (id, body) => post(`/calls/${enc(id)}/answer`, body),
    snooze: (id, when) => post("/snooze", { id, when }, desk),
    retryRelay: (id) => post("/retry", { id }, desk),
    refreshAll: () => post("/refresh", {}, desk),
    refreshResults: () => get("/refresh", desk),
    refreshChoose: (id, choice) => post("/refresh/choose", { id, choice }, desk),
    refreshConfirm: (id) => post("/refresh/confirm", { id }, desk),
    auth: () => get("/auth"),
    tell: (lane, text) => post("/tell", { lane, text }),
    auto: () => get("/auto"),
    setAuto: (body) => post("/auto", body),
  };
}

/**
 * Call fn now and then every ms milliseconds (never overlapping), handing each result to onData. Errors go to
 * onError when given. Returns a stop function.
 */
export function poll<T>(
  fn: () => Promise<T>,
  ms: number,
  onData: (data: T) => void,
  onError?: (err: unknown) => void,
): () => void {
  let stopped = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const tick = async () => {
    try {
      const data = await fn();
      if (!stopped) onData(data);
    } catch (e) {
      if (!stopped) onError?.(e);
    }
    if (!stopped) timer = setTimeout(tick, ms);
  };
  void tick();
  return () => {
    stopped = true;
    if (timer !== undefined) clearTimeout(timer);
  };
}
