// Mock mode: an Api served from the contract fixtures (test/fixtures/ui/api/*.json) as they are. Used with
// ?mock=1 in the URL, or when the page carries no token (a plain `bun run dev`). Writes resolve ok and change nothing.
import type { Api } from "./client";
import type {
  AuthState,
  AutoDesk,
  AutoState,
  BurnState,
  CallsState,
  DecideChatPage,
  DecisionsState,
  DesksState,
  DraftText,
  Health,
  InputResult,
  LanesState,
  OutboxState,
  RelayState,
  Screen,
  TranscriptPage,
} from "./types";
import healthJson from "../../../test/fixtures/ui/api/health.json";
import lanesJson from "../../../test/fixtures/ui/api/lanes.json";
import transcriptJson from "../../../test/fixtures/ui/api/transcript.json";
import screenJson from "../../../test/fixtures/ui/api/screen.json";
import callsJson from "../../../test/fixtures/ui/api/calls.json";
import authJson from "../../../test/fixtures/ui/api/auth.json";
import autoJson from "../../../test/fixtures/ui/api/auto.json";
import burnJson from "../../../test/fixtures/ui/api/burn.json";
import outboxJson from "../../../test/fixtures/ui/api/outbox.json";
import decisionsJson from "../../../test/fixtures/ui/api/decisions-recent.json";
import relayJson from "../../../test/fixtures/ui/api/relay-messages.json";
import outboxTextJson from "../../../test/fixtures/ui/api/outbox-text.json";
import desksJson from "../../../test/fixtures/ui/api/desks.json";
import decideChatJson from "../../../test/fixtures/ui/api/decide-chat.json";

// JSON imports widen literal unions to string; the fixtures are the contract's examples, so cast through unknown.
const health = healthJson as unknown as Health;
const lanes = lanesJson as unknown as LanesState;
const transcript = transcriptJson as unknown as TranscriptPage;
const screen = screenJson as unknown as Screen;
const calls = callsJson as unknown as CallsState;
const auth = authJson as unknown as AuthState;
const auto = autoJson as unknown as AutoState;
const burn = burnJson as unknown as BurnState;
const outbox = outboxJson as unknown as OutboxState;
const decisions = decisionsJson as unknown as DecisionsState;
const relay = relayJson as unknown as RelayState;
const draftText = outboxTextJson as unknown as DraftText;
const desks = desksJson as unknown as DesksState;
const decideChat = decideChatJson as unknown as DecideChatPage;

/** #989: features health.json does not list until every module is merged; the mock serves them all. */
export const HOME_FEATURES = ["burn", "outbox", "decisions-recent", "relay-messages", "desks", "outbox-text", "outbox-snooze", "decide-chat", "answer-version", "input-images"];

/** The panels' ages count from `at`, so the mock's data is always a few seconds old. */
function fresh<T extends { at: string | null }>(v: T): T {
  return { ...copy(v), at: new Date(Date.now() - 8000).toISOString() };
}

/** A deep copy, so a caller that mutates a result never changes the fixture. */
function copy<T>(v: T): T {
  return JSON.parse(JSON.stringify(v)) as T;
}

export function isMockMode(search: string = globalThis.location?.search ?? "", token: string | null = null): boolean {
  return new URLSearchParams(search).get("mock") === "1" || !token;
}

export function createMockApi(): Api {
  const ok = (detail: string, extra: Partial<InputResult> = {}): Promise<InputResult> =>
    Promise.resolve({ ok: true, detail, ...extra });
  // The switch is the one mock write that changes what a read returns, so the toggle can be tried in mock mode.
  const switches: AutoDesk[] = copy(auto.desks);
  return {
    health: async () => ({ ...copy(health), features: [...new Set([...health.features, ...HOME_FEATURES])] }),
    lanes: async () => copy(lanes),
    transcript: async (lane, after) => {
      const page = copy(transcript);
      page.lane = lane;
      // With a cursor the mock has nothing newer to give.
      if (after) {
        page.messages = [];
        page.patches = [];
      }
      return page;
    },
    screen: async (lane) => ({ ...copy(screen), lane }),
    input: () => ok("typed"),
    keys: () => ok("sent"),
    calls: async () => copy(calls),
    answer: (id, body) => {
      const call = calls.calls.find((c) => c.id === id);
      const typed = "letter" in body ? `${call?.num ?? id}${body.letter}` : `${id}: ${body.text}`;
      return ok("typed", { typed });
    },
    snooze: async (id) => ({ ok: true, id, snoozedUntil: "2026-12-02T14:02:00Z", text: `${id} snoozed until Wed 2026-12-02 14:02 UTC.` }),
    snoozeTopic: async (topic, ids) => ({
      ok: true, topic, snoozed: ids, skipped: [], snoozedUntil: "2026-12-02T14:02:00Z",
      text: `topic ${topic}: ${ids.join(" ")} snoozed until Wed 2026-12-02 14:02 UTC.`,
    }),
    unsnooze: async (id) => ({ ok: true, id, text: `${id} is back in the open calls.` }),
    shown: async (calls) => ({ ok: true, counted: calls.length }),
    retryRelay: async (id) => ({ ok: true, id, delivery: {}, status: "relayed" }),
    refreshAll: async () => ({ at: "2026-12-01T14:02:00Z", rows: [], ungrounded: 0, errors: [] }),
    refreshResults: async () => ({ rows: [] }),
    refreshChoose: async () => ({ ok: true }),
    refreshConfirm: async () => ({ ok: true }),
    auth: async () => copy(auth),
    tell: () => ok("delivered"),
    auto: async () => ({ desks: copy(switches) }),
    setAuto: async (body) => {
      const hit = switches.filter((d) => body.desk === "all" || d.desk === body.desk);
      for (const d of hit) {
        d.on = body.on;
        d.since = body.on ? null : "2026-12-01T14:02:00Z";
        d.until = null;
        d.text = body.on ? "auto: on" : "auto: off (since 14:02" + (body.for ? ", back on in " + body.for : "") + ")";
      }
      return { desks: copy(hit) };
    },
    burn: async () => fresh(burn),
    outbox: async () => fresh(outbox),
    decisionsRecent: async () => fresh(decisions),
    relayMessages: async () => fresh(relay),
    desks: async () => fresh(desks),
    snoozeDraft: async (id) => ({ ok: true, id, snoozedUntil: "2026-12-02T14:02:00Z" }),
    draftText: async (id) => {
      const row = outbox.drafts?.find((d) => d.id === id);
      return id === draftText.id
        ? copy(draftText)
        : { ...draftText, id, text: row?.line ?? "", number: row?.number ?? null, way: row?.number ? "send" : null, cardWhy: row?.number ? null : "its card hasn't been shown yet" };
    },
    decideChat: async (q) => {
      const page = copy(decideChat);
      if (q?.after || q?.before) page.cards = []; // nothing newer and nothing older
      return page;
    },
  };
}
