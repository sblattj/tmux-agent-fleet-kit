// Mount point state: the tab list (CMD, MTR, LRN, then one per worker lane), polling of lanes, calls, auth and the
// /health handshake at the api-v1.md intervals, and the active tab. Owner: lead (fe-shell wires the tab bar lanes and the shortcuts).
import { useEffect, useMemo, useState, type JSX } from "react";
import { poll, type Api } from "./api/client";
import type { AuthState, Call, Health, LanesState, TabSpec } from "./api/types";
import { FeaturesContext, HEALTH_MS, HubTooOld, featureSet } from "./api/features";
import { AuthBanner } from "./shell/AuthBanner";
import { TabBar } from "./shell/TabBar";
import { Workspace } from "./shell/Workspace";
import { tabIndexForKey } from "./shell/status";

export const LANES_MS = 1500;
export const CALLS_MS = 1500;
export const AUTH_MS = 1000;

const FIXED: TabSpec[] = [
  { id: "cmd", kind: "cmd", label: "CMD" },
  { id: "mtr", kind: "mtr", label: "MTR" },
  { id: "lrn", kind: "lrn", label: "LRN" },
];

/**
 * A worker lane is a listed lane whose role is not a desk slot. Filtering on role, not on the names in `desks`,
 * keeps a second desk entry (a parked old DECIDE) off the lane tabs.
 */
export function buildTabs(lanes: LanesState | null): TabSpec[] {
  if (!lanes) return FIXED;
  const slots = new Set(Object.keys(lanes.desks));
  const workers = lanes.lanes.filter((l) => !slots.has(l.role));
  return FIXED.concat(workers.map((l) => ({ id: "lane:" + l.name, kind: "lane" as const, label: l.name, lane: l.name })));
}

export function App(p: { api: Api }): JSX.Element {
  const [lanes, setLanes] = useState<LanesState | null>(null);
  const [calls, setCalls] = useState<Call[]>([]);
  const [auth, setAuth] = useState<AuthState | null>(null);
  const [active, setActive] = useState("cmd");
  const [health, setHealth] = useState<Health | null>(null);

  useEffect(() => {
    const stops = [
      poll(() => p.api.lanes(), LANES_MS, setLanes),
      poll(() => p.api.calls(), CALLS_MS, (c) => setCalls(c.calls)),
      poll(() => p.api.auth(), AUTH_MS, setAuth),
      // The handshake: a restarted hub may bring other features, so keep asking.
      poll(() => p.api.health(), HEALTH_MS, setHealth),
    ];
    return () => stops.forEach((s) => s());
  }, [p.api]);

  const tabs = useMemo(() => buildTabs(lanes), [lanes]);
  const features = useMemo(() => featureSet(health), [health]);
  const tab = tabs.find((t) => t.id === active) ?? tabs[0]!;

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const i = tabIndexForKey(e);
      if (i !== null && tabs[i]) {
        e.preventDefault();
        setActive(tabs[i]!.id);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [tabs]);

  return (
    <FeaturesContext.Provider value={features}>
    <div className="app">
      <HubTooOld health={health} />
      <AuthBanner auth={auth} />
      <TabBar tabs={tabs} active={tab.id} onPick={setActive} lanes={lanes?.lanes} />
      {lanes ? (
        <Workspace tab={tab} lanes={lanes} calls={calls} api={p.api} />
      ) : (
        <div className="ws muted">Loading lanes...</div>
      )}
    </div>
    </FeaturesContext.Provider>
  );
}
