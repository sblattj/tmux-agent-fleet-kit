// A unified line diff of one Edit/MultiEdit/Write change, with +/- counts in its header.
import type { JSX } from "react";
import type { Diff } from "../api/types";
import { countDiff, lineDiff } from "./model";

export function DiffCountBadge(p: { added: number; removed: number }): JSX.Element {
  return (
    <span className="diff-counts">
      <span className="diff-add">+{p.added}</span> <span className="diff-del">-{p.removed}</span>
    </span>
  );
}

export function DiffView(p: { diff: Diff }): JSX.Element {
  const lines = lineDiff(p.diff.old, p.diff.new);
  const c = countDiff(lines);
  return (
    <figure className="diff" data-path={p.diff.path}>
      <figcaption className="diff-head">
        <span className="diff-path">{p.diff.path}</span>
        {p.diff.old === null && <span className="diff-new-file">new file</span>}
        <DiffCountBadge added={c.added} removed={c.removed} />
      </figcaption>
      <pre className="diff-body">
        {lines.map((l, i) => (
          <div key={i} className={l.op === "+" ? "dl dl-add" : l.op === "-" ? "dl dl-del" : "dl dl-ctx"}>
            <span className="dl-op" aria-hidden="true">
              {l.op}
            </span>
            {l.text}
          </div>
        ))}
      </pre>
    </figure>
  );
}
