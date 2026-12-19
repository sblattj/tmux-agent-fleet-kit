// Token totals for the last hour, day, 3 days and week (`fleet burn`). Tokens only. A window the hub can't read is
// null and shows as unknown, never as 0.
import type { JSX } from "react";
import type { BurnState, PanelProps } from "../../api/types";
import { tokens } from "./format";
import { RightPanel } from "./RightPanel";

export type TokensProps = PanelProps<BurnState>;

const TILES = [
  { key: "h1", label: "1h", long: "last hour" },
  { key: "h24", label: "24h", long: "last 24 hours" },
  { key: "d3", label: "3d", long: "last 3 days" },
  { key: "d7", label: "7d", long: "last 7 days" },
] as const;

export function Tokens(p: TokensProps): JSX.Element {
  const d = p.data;
  // Four nulls while the first read runs, or after it failed, are no data yet; after a good read they are unknown.
  const has = d !== null && (TILES.some((t) => d[t.key]) || (!d.loading && p.error === null));
  return (
    <RightPanel label="Tokens" cmd="fleet burn" state={p} has={has}>
      <div className="right-burn">
        <dl className="right-tiles">
          {TILES.map((t) => {
            const text = tokens(d?.[t.key]?.total);
            return (
              <div className="right-tile" key={t.key}>
                <dt title={t.long}>{t.label}</dt>
                <dd className={text === "unknown" ? "right-unknown" : undefined}>{text}</dd>
              </div>
            );
          })}
        </dl>
      </div>
    </RightPanel>
  );
}
