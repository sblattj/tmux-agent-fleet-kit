// The quiet place for Refresh all, Results, Retry and Notify (#985, #989): closed, at the foot of the left column. A relay
// that failed shows on the closed line, so it is never hidden.
import type { JSX } from "react";
import type { Api } from "../api/client";
import type { CallsState } from "../api/types";
import { CallToolbar } from "../calls/CallToolbar";

export function Tools(p: { calls: CallsState; api: Api }): JSX.Element | null {
  if (p.calls.notify === undefined) return null; // an older hub has none of them
  const failed = (p.calls.retries ?? []).filter((r) => r.badge === "failed").length;
  return (
    <details className="home-tools">
      <summary>
        Call tools
        {failed > 0 && <span className="home-tools-failed"> · {failed} not delivered</span>}
      </summary>
      <CallToolbar tools={p.calls} api={p.api} />
    </details>
  );
}
