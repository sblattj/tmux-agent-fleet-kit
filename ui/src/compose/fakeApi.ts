// A recording Api for the fe-compose tests: every call is logged, and each write can be made to fail.
import type { Api } from "../api/client";
import { createMockApi } from "../api/mock";
import type { InputResult } from "../api/types";

export type Seen = { fn: string; args: unknown[] };

export function recordingApi(over: Partial<Api> = {}): { api: Api; seen: Seen[] } {
  const seen: Seen[] = [];
  const base = { ...createMockApi(), ...over } as Api;
  const api = Object.fromEntries(
    Object.entries(base).map(([fn, impl]) => [
      fn,
      (...args: unknown[]) => {
        seen.push({ fn, args });
        return (impl as (...a: unknown[]) => Promise<unknown>)(...args);
      },
    ]),
  ) as unknown as Api;
  return { api, seen };
}

export const okResult = (r: InputResult) => () => Promise.resolve(r);
