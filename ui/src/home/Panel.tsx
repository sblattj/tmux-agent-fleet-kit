// One panel of the main screen (#989): its name, the `fleet` verb that prints the same thing, and its rows.
import type { JSX, ReactNode } from "react";

export function Panel(p: {
  label: string;
  /** shown after the name: "Waiting on you · 5" */
  count?: number | null;
  /** the real verb, "fleet decisions lr" */
  cmd: string;
  /** one muted line: loading, the age of old data, or why there is nothing */
  note?: ReactNode;
  children?: ReactNode;
}): JSX.Element {
  return (
    <section className="panel" aria-label={p.label}>
      <header className="panel-head">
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
