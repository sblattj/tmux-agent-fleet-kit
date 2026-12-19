// The latest answered calls (`fleet decisions recent`): date, the question on one line, the pick.
import type { JSX } from "react";
import type { DecisionsState, PanelProps } from "../../api/types";
import { oneLine, shortDate } from "./format";
import { RightPanel, useShort } from "./RightPanel";

export type DecisionsProps = PanelProps<DecisionsState>;

const FIRST = 5;

export function Decisions(p: DecisionsProps): JSX.Element {
  const list = p.data?.decisions ?? null;
  const all = list ?? [];
  const { rows, more } = useShort(all, FIRST, "decisions");
  return (
    <RightPanel label="Decisions" cmd="fleet decisions recent" state={p} has={list !== null} empty={all.length ? null : "No answered calls yet"}>
      <ul className="right-list">
        {rows.map((d) => {
          const q = oneLine(d.question) || d.id;
          const pick = oneLine(d.pick) || oneLine(d.kind);
          return (
            <li className="one" key={d.id}>
              <time className="right-date" dateTime={d.at}>
                {shortDate(d.at)}
              </time>
              <span className="grow" title={`${d.id}: ${q}`}>
                {q}
              </span>
              {pick && (
                <span className="right-pick" title={oneLine(d.answer) || pick}>
                  <span className="right-sr">picked </span>
                  {pick}
                </span>
              )}
            </li>
          );
        })}
      </ul>
      {more}
    </RightPanel>
  );
}
