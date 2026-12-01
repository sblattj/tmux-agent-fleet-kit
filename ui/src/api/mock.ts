// Mock mode: an Api served from the contract fixtures (test/fixtures/ui/api/*.json) as they are. Used with
// ?mock=1 in the URL, or when the page carries no token (a plain `bun run dev`). Writes resolve ok and change nothing.
import type { Api } from "./client";
import type {
  AuthState,
  CallsState,
  Health,
  InputResult,
  LanesState,
  Screen,
  TranscriptPage,
} from "./types";
import healthJson from "../../../test/fixtures/ui/api/health.json";
import lanesJson from "../../../test/fixtures/ui/api/lanes.json";
import transcriptJson from "../../../test/fixtures/ui/api/transcript.json";
import screenJson from "../../../test/fixtures/ui/api/screen.json";
import callsJson from "../../../test/fixtures/ui/api/calls.json";
import authJson from "../../../test/fixtures/ui/api/auth.json";

// JSON imports widen literal unions to string; the fixtures are the contract's examples, so cast through unknown.
const health = healthJson as unknown as Health;
const lanes = lanesJson as unknown as LanesState;
const transcript = transcriptJson as unknown as TranscriptPage;
const screen = screenJson as unknown as Screen;
const calls = callsJson as unknown as CallsState;
const auth = authJson as unknown as AuthState;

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
  return {
    health: async () => copy(health),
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
    auth: async () => copy(auth),
    tell: () => ok("delivered"),
  };
}
