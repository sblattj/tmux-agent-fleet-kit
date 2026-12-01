// The tab bar: CMD, MTR and LRN first and set apart, then one big tab per worker lane. Owner: fe-shell.
import type { JSX } from "react";
import type { TabSpec } from "../api/types";

export function TabBar(p: { tabs: TabSpec[]; active: string; onPick: (id: string) => void }): JSX.Element {
  return (
    <nav className="tabbar" role="tablist">
      {p.tabs.map((t, i) => (
        <button
          key={t.id}
          type="button"
          role="tab"
          aria-selected={t.id === p.active}
          className={"tab" + (t.kind === "lane" ? " tab-lane" : " tab-fixed") + (t.id === p.active ? " active" : "")}
          title={i < 9 ? `Cmd/Ctrl+${i + 1}` : undefined}
          onClick={() => p.onPick(t.id)}
        >
          {t.label}
        </button>
      ))}
    </nav>
  );
}
