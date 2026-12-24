// The hub client (docs/ui/api-v1.md): the X-Fleet-Token header on every call, ETag/If-None-Match caching on GETs
// (a 304 returns the cached body), errors thrown as ApiError, and a small poll helper.
import {
  ApiError,
  type AnswerBody,
  type AnswerEntry,
  type AnswersState,
  type AuthState,
  type AutoBody,
  type AutoState,
  type BurnState,
  type CallsState,
  type DecideChatPage,
  type DecisionsState,
  type Health,
  type InputImage,
  type InputResult,
  type Key,
  type LanesState,
  type OutboxState,
  type PutAnswers,
  type RefreshState,
  type RelayState,
  type DesksState,
  type DraftText,
  type RetryResult,
  type ShownCall,
  type Screen,
  type SnoozeResult,
  type SnoozeTopicResult,
  type UndoResult,
  type UnsnoozeResult,
  type TranscriptPage,
} from "./types";

export interface Api {
  health(): Promise<Health>;
  lanes(): Promise<LanesState>;
  transcript(lane: string, after?: string): Promise<TranscriptPage>;
  screen(lane: string, lines?: number): Promise<Screen>;
  /** images: only for a hub that lists the feature input-images */
  input(lane: string, text: string, submit: boolean, images?: InputImage[]): Promise<InputResult>;
  keys(lane: string, keys: Key[]): Promise<InputResult>;
  calls(): Promise<CallsState>;
  answer(id: string, body: AnswerBody): Promise<InputResult>;
  /** #1078: the answers that wait in the hub or just left it; the hub types them, so the page may close */
  answers(): Promise<AnswersState>;
  putAnswer(body: PutAnswers): Promise<{ entry: AnswerEntry }>;
  undoAnswer(id: string): Promise<UndoResult>;
  settleAnswer(id: string): Promise<{ entry: AnswerEntry }>;
  /** #985: the older decisions page's own routes, so both pages leave the same state */
  snooze(id: string, when: string): Promise<SnoozeResult>;
  /** #1069: only the calls in `ids`, the ones that were on the page */
  snoozeTopic(topic: string, ids: string[], when: string): Promise<SnoozeTopicResult>;
  unsnooze(id: string, token: string | null): Promise<UnsnoozeResult>;
  /** #1052: these calls were on screen, in a visible tab */
  shown(calls: ShownCall[]): Promise<{ ok: boolean; counted: number }>;
  retryRelay(id: string): Promise<RetryResult>;
  refreshAll(): Promise<RefreshState>;
  refreshResults(): Promise<RefreshState>;
  refreshChoose(id: string, choice: "A" | "B"): Promise<unknown>;
  refreshConfirm(id: string): Promise<unknown>;
  auth(): Promise<AuthState>;
  tell(lane: string | null, text: string): Promise<InputResult>;
  auto(): Promise<AutoState>;
  setAuto(body: AutoBody): Promise<AutoState>;
  /** #989: the main screen's panels. An older hub answers 404, one without the module 501 (see isUnsupported). */
  burn(): Promise<BurnState>;
  outbox(): Promise<OutboxState>;
  decisionsRecent(limit?: number): Promise<DecisionsState>;
  relayMessages(limit?: number): Promise<RelayState>;
  desks(): Promise<DesksState>;
  draftText(id: string): Promise<DraftText>;
  snoozeDraft(id: string, when: string): Promise<SnoozeResult>;
  decideChat(q?: ChatQuery): Promise<DecideChatPage>;
}

/** Which page of the DECIDE chat: what came after a cursor, the page before one, or (neither) the newest cards. */
export interface ChatQuery {
  after?: string;
  before?: string;
  limit?: number;
}

/** The hub has no such route (an older hub, or its module is not there). Not for a 404 about a lane or a call. */
export function isUnsupported(e: unknown): boolean {
  return e instanceof ApiError && ((e.status === 404 && e.error === "not_found") || e.status === 501);
}

function qs(q: Record<string, string | number | undefined>): string {
  const p = Object.entries(q).filter(([, v]) => v !== undefined);
  return p.length ? "?" + p.map(([k, v]) => `${k}=${enc(String(v))}`).join("&") : "";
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
  // One entry per route, not per URL: a cursor in the query changes all day, and each page would stay in memory.
  const cache = new Map<string, { url: string; etag: string; body: unknown }>();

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
    const key = url.replace(/\?.*$/, "");
    const last = cache.get(key);
    const hit = last?.url === url ? last : undefined;
    if (hit) headers["If-None-Match"] = hit.etag;
    const res = await fetchFn(url, { method: "GET", headers });
    if (res.status === 304 && hit) return hit.body as T;
    if (!res.ok) return fail(res);
    const body = (await res.json()) as T;
    const etag = res.headers.get("ETag");
    if (etag) cache.set(key, { url, etag, body });
    else cache.delete(key);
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
    input: (lane, text, submit, images) => post(`/lanes/${enc(lane)}/input`, images ? { text, submit, images } : { text, submit }),
    keys: (lane, keys) => post(`/lanes/${enc(lane)}/keys`, { keys }),
    calls: () => get("/calls"),
    answer: (id, body) => post(`/calls/${enc(id)}/answer`, body),
    answers: () => get("/answers"),
    putAnswer: (body) => post("/answers", body),
    undoAnswer: (id) => post(`/answers/${enc(id)}/undo`, {}),
    settleAnswer: (id) => post(`/answers/${enc(id)}/settle`, {}),
    snooze: (id, when) => post("/snooze", { id, when }, desk),
    snoozeTopic: (topic, ids, when) => post("/snooze", { topic, ids, when }, desk),
    unsnooze: (id, token) => post("/unsnooze", { id, token }, desk),
    shown: (calls) => post("/shown", { calls }, desk),
    retryRelay: (id) => post("/retry", { id }, desk),
    refreshAll: () => post("/refresh", {}, desk),
    refreshResults: () => get("/refresh", desk),
    refreshChoose: (id, choice) => post("/refresh/choose", { id, choice }, desk),
    refreshConfirm: (id) => post("/refresh/confirm", { id }, desk),
    auth: () => get("/auth"),
    tell: (lane, text) => post("/tell", { lane, text }),
    auto: () => get("/auto"),
    setAuto: (body) => post("/auto", body),
    burn: () => get("/burn"),
    outbox: () => get("/outbox"),
    decisionsRecent: (limit) => get("/decisions/recent" + qs({ limit })),
    relayMessages: (limit) => get("/relay/messages" + qs({ limit })),
    desks: () => get("/desks"),
    draftText: (id) => get(`/outbox/${encodeURIComponent(id)}/text`),
    snoozeDraft: (id, when) => post(`/outbox/${encodeURIComponent(id)}/snooze`, { when }),
    decideChat: (q = {}) => get("/decide/chat" + qs({ after: q.after, before: q.before, limit: q.limit })),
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
