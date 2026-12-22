// Mount point state: the tab list (HOME, CMD, MTR and LRN while their desks exist, then one per worker lane),
// polling of lanes, calls, auth and the
// /health handshake at the api-v1.md intervals, and the active tab. Owner: lead (fe-shell wires the tab bar lanes and the shortcuts).
import { useEffect, useMemo, useState, type JSX } from "react";
import { type Api } from "./api/client";
import type { AuthState, CallsState, DeskSlot, Health, LanesState, TabSpec } from "./api/types";
import { FeaturesContext, HEALTH_MS, HubTooOld, featureSet } from "./api/features";
import { Home } from "./home/Home";
import { callKey } from "./home/item";
import { useRoute } from "./home/useRoute";
import { CountShown } from "./calls/onScreen";
import { useCallNotifications } from "./calls/notify";
import { AuthBanner } from "./shell/AuthBanner";
import { TabBar } from "./shell/TabBar";
import { Workspace } from "./shell/Workspace";
import { tabIndexForKey } from "./shell/status";

export const LANES_MS = 1500;
export const CALLS_MS = 1500;
export const AUTH_MS = 1000;

/** The main screen (#989). It stays tab 0: the desktop app's Decisions menu entry asks for that tab (#985). */
const HOME: TabSpec = { id: "home", kind: "home", label: "HOME" };
const CMD: TabSpec = { id: "cmd", kind: "cmd", label: "CMD" };
/** The tabs of desks that 1.0 retired: shown while the fleet still runs one of the tab's desks (#984). */
const OLD_DESK_TABS: { tab: TabSpec; slots: DeskSlot[] }[] = [
  { tab: { id: "mtr", kind: "mtr", label: "MTR" }, slots: ["watch", "browse"] },
  { tab: { id: "lrn", kind: "lrn", label: "LRN" }, slots: ["learn"] },
];

/**
 * A worker lane is a listed lane whose role is not a desk slot. Filtering on role, not on the names in `desks`,
 * keeps a second desk entry (a parked old DECIDE) off the lane tabs.
 */
export function buildTabs(lanes: LanesState | null): TabSpec[] {
  if (!lanes) return [HOME, CMD];
  const gone = new Set<string>(lanes.retired ?? []);
  const old = OLD_DESK_TABS.filter((o) => o.slots.some((s) => !gone.has(s))).map((o) => o.tab);
  const slots = new Set(Object.keys(lanes.desks));
  const workers = lanes.lanes.filter((l) => !slots.has(l.role));
  return [HOME, CMD, ...old].concat(workers.map((l) => ({ id: "lane:" + l.name, kind: "lane" as const, label: l.name, lane: l.name })));
}

export function App(p: { api: Api }): JSX.Element {
  const { data: lanes } = useRoute<LanesState>(() => p.api.lanes(), LANES_MS);
  const { data: calls, reload: reloadCalls } = useRoute<CallsState>(() => p.api.calls(), CALLS_MS);
  const { data: auth } = useRoute<AuthState>(() => p.api.auth(), AUTH_MS);
  // The handshake: a restarted hub may bring other features, so keep asking.
  const { data: health } = useRoute<Health>(() => p.api.health(), HEALTH_MS);
  const [active, setActive] = useState("home");
  const [held, setHeld] = useState<string | null>(null); // the call or draft kept open on HOME, by its item key
  const [text, setText] = useState(""); // HOME's text box, kept through a tab change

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

  useCallNotifications(calls, (id) => {
    setActive("home");
    setHeld(callKey(id));
  });

  return (
    <FeaturesContext.Provider value={features}>
    <CountShown report={(shown) => p.api.shown(shown)}>
    <div className="app">
      <HubTooOld health={health} />
      <AuthBanner auth={auth} />
      {tab.kind !== "home" && <TabBar tabs={tabs} active={tab.id} onPick={setActive} lanes={lanes?.lanes} />}
      {tab.kind === "home" ? (
        <Home
          api={p.api}
          lanes={lanes}
          calls={calls}
          text={text}
          onText={setText}
          held={held}
          onHold={setHeld}
          onOpenTab={setActive}
          onReloadCalls={reloadCalls}
        />
      ) : lanes ? (
        <Workspace tab={tab} lanes={lanes} calls={calls} api={p.api} />
      ) : (
        <div className="ws muted">Loading lanes...</div>
      )}
    </div>
    </CountShown>
    </FeaturesContext.Provider>
  );
}
