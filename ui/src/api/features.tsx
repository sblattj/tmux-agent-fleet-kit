// The api-v1 version handshake on the client side (docs/ui/api-v1.md, "Version handshake"). App polls /health and
// provides the hub's feature list here. A control whose feature the hub does not list is hidden. Until /health has
// answered (null), every control shows: the hub still refuses a stubbed endpoint with 501, so failing open costs
// one error line, while failing closed would hide every control on a slow first poll. Owner: lead.
import { createContext, useContext, type JSX } from "react";
import type { Health } from "./types";

export const API_VERSION = 1;
export const HEALTH_MS = 10000;

/** The hub's features, or null while unknown. */
export const FeaturesContext = createContext<ReadonlySet<string> | null>(null);

export function featureSet(h: Health | null): ReadonlySet<string> | null {
  return h && Array.isArray(h.features) ? new Set(h.features) : null;
}

/** True when the hub lists the feature, or when the list is not known yet. */
export function useFeature(name: string): boolean {
  const f = useContext(FeaturesContext);
  return f === null || f.has(name);
}

/** A bar over everything when the hub speaks another API version. Null for a matching or unknown hub. */
export function HubTooOld(p: { health: Health | null }): JSX.Element | null {
  if (!p.health || p.health.api === API_VERSION) return null;
  return (
    <div className="hub-too-old" role="status">
      Hub too old: it speaks API v{String(p.health.api)}, this UI needs v{API_VERSION}. Update the kit and restart
      `fleet ui`.
    </div>
  );
}
