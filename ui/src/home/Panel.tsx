// One panel of the main screen (#989): its name and its rows. The `fleet` verb that prints the same thing shows when the
// mouse or the keyboard focus is on the header. It lies over the header, so nothing moves when it comes.
import type { JSX, ReactNode } from "react";

export function Panel(p: {
  label: string;
  /** shown after the name: "Lanes · 5" */
  count?: number | string | null;
  /** the real verb, "fleet decisions lr" */
  cmd: string;
  /** one muted line: loading, the age of old data, or why there is nothing */
  note?: ReactNode;
  className?: string;
  children?: ReactNode;
}): JSX.Element {
  return (
    <section className={p.className ? `panel ${p.className}` : "panel"} aria-label={p.label}>
      <header className="panel-head" tabIndex={0}>
        <h2 className="panel-label">
          {p.label}
          {p.count == null ? null : <span className="panel-count"> · {p.count}</span>}
        </h2>
        <code className="panel-cmd">{p.cmd}</code>
      </header>
      {p.children}
      {p.note ? <p className="panel-note">{p.note}</p> : null}
    </section>
  );
}
