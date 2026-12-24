// What people wrote while a call was tabled (#1078): on the call once it is back, and under it in the snoozed list. The CMD tab's cards show it too.
import type { JSX } from "react";
import type { TabledWords } from "../api/types";

export const BACK = "This call was snoozed and is back.";

function when(at: string): string {
  const d = new Date(at);
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleString("en", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false });
}

export function Tabled(p: { words?: TabledWords | null; title?: string }): JSX.Element | null {
  const w = p.words;
  if (!w) return null;
  const lines: [string, string][] = [
    ["Why it waited", w.reason],
    ["Saved note", w.note],
    ["Next step", w.next],
    ["Files", w.files.join(", ")],
    ...w.notes.map((n): [string, string] => [["Note", n.by && `by ${n.by}`, when(n.at)].filter(Boolean).join(" "), n.text]),
  ];
  return (
    <div className="tabled" role="group" aria-label={p.title ?? "Written while it was snoozed"}>
      {p.title && <b>{p.title}</b>}
      {lines.map(([label, text], i) =>
        text ? (
          <div key={i}>
            <span className="muted">{label}:</span> {text}
          </div>
        ) : null,
      )}
    </div>
  );
}
