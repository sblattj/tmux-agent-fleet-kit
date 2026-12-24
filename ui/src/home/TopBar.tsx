// The line across the top (#1078): how much is open, the filter, and what the fleet is doing in four numbers that jump to
// their panel.
import { useState, type JSX, type Ref } from "react";
import { setTheme, themeNow } from "../theme";
import { areaName, filtering, NO_FILTER, type Filter, type Kind } from "./callFacts";

const KINDS: [Kind, string][] = [
  ["", "Every call"],
  ["look", "Needs a look"],
  ["due", "Due or urgent"],
  ["waits", "Lanes waiting"],
];

export interface TopBarProps {
  open: number | null;
  snoozed: number | undefined;
  shown: number;
  filter: Filter;
  onFilter(f: Filter): void;
  areas: string[];
  filterRef: Ref<HTMLInputElement>;
  /** what the fleet does, each with the panel it jumps to */
  stats: { text: string; panel: string }[];
  onJump(panel: string): void;
  onDesks(): void;
  onKeys(): void;
  onChat(): void;
}

export function TopBar(p: TopBarProps): JSX.Element {
  const { filter: f } = p;
  const [theme, setNow] = useState(themeNow);
  const other = theme === "light" ? "dark" : "light";
  return (
    <header className="topbar">
      <div className="home-brand">
        <svg width="18" height="18" viewBox="0 0 18 18" aria-hidden="true">
          <rect x="1" y="2" width="4" height="14" rx="1.5" fill="currentColor" opacity="0.55" />
          <rect x="7" y="2" width="4" height="14" rx="1.5" fill="currentColor" />
          <rect x="13" y="2" width="4" height="14" rx="1.5" fill="currentColor" opacity="0.55" />
        </svg>
        <h1>Fleet</h1>
      </div>
      <span className="top-count">
        <b>{p.open === null ? "Loading" : `${p.open} open`}</b>
        {p.snoozed !== undefined && (
          <>
            {", "}
            <button type="button" className="btn-link" onClick={() => p.onJump("Snoozed")}>
              {p.snoozed} snoozed
            </button>
          </>
        )}
      </span>
      <div className="top-filter" role="search">
        <input
          ref={p.filterRef}
          type="search"
          value={f.q}
          aria-label="Filter the calls"
          placeholder="Filter ( / )"
          onChange={(e) => p.onFilter({ ...f, q: e.target.value })}
          onKeyDown={(e) => {
            if (e.key !== "Escape" || e.nativeEvent.isComposing) return;
            e.preventDefault();
            e.stopPropagation();
            if (f.q) p.onFilter({ ...f, q: "" });
            else e.currentTarget.blur();
          }}
        />
        <select aria-label="Area" value={f.area} onChange={(e) => p.onFilter({ ...f, area: e.target.value })}>
          <option value="">Every area</option>
          {p.areas.map((a) => (
            <option key={a} value={a}>
              {areaName(a)}
            </option>
          ))}
        </select>
        <select aria-label="Kind" value={f.kind} onChange={(e) => p.onFilter({ ...f, kind: e.target.value as Kind })}>
          {KINDS.map(([k, label]) => (
            <option key={k} value={k}>
              {label}
            </option>
          ))}
        </select>
        {filtering(f) && (
          <span className="top-shown">
            {p.shown} shown{" "}
            <button type="button" className="btn-link" onClick={() => p.onFilter(NO_FILTER)}>
              Show all
            </button>
          </span>
        )}
      </div>
      <div className="top-stats">
        {p.stats.map((s) => (
          <button key={s.panel} type="button" title={`Go to ${s.panel}`} onClick={() => p.onJump(s.panel)}>
            {s.text}
          </button>
        ))}
      </div>
      <button type="button" className="home-desks phone-only" onClick={p.onChat}>
        Chat
      </button>
      <button type="button" className="home-desks" title="AUTH, ROUTE and DECIDE as chats or terminals (Cmd/Ctrl+2)" onClick={p.onDesks}>
        Desks
      </button>
      <button
        type="button"
        className="home-desks"
        aria-label={`Use the ${other} colours`}
        title={`Use the ${other} colours`}
        onClick={() => {
          setTheme(other);
          setNow(other);
        }}
      >
        {theme === "light" ? "Dark" : "Light"}
      </button>
      <button type="button" className="home-desks phone-not" aria-label="Keys" title="Every key ( ? )" onClick={p.onKeys}>
        ?
      </button>
    </header>
  );
}
