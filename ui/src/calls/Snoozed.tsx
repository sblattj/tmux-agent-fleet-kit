// The snoozed calls (#1069): the count is a button that opens the list, and each row can be brought back to the open calls.
// It never answers a call. A row that left the list stays where it was, marked, until the list is closed: a second click
// then can't land on the next call, and a call that was answered or came back by itself does not just vanish.
// Owner: fe-compose.
import { useLayoutEffect, useRef, useState, type JSX } from "react";
import type { Api } from "../api/client";
import type { CallTools, SnoozedCall } from "../api/types";
import { errorNote } from "../compose/errorNote";
import { Tabled } from "../home/Tabled";

export const OLD_HUB = "This hub can't list its snoozed calls. Update the fleet kit and restart fleet ui.";
export const LEFT = "No longer snoozed: it came back, was answered or was closed.";
const LONG = 160;

type Said = { token: string | null; text: string; error: boolean };

function Row(p: { row: SnoozedCall; here: boolean; said?: Said; onBack: () => void; busy: boolean }): JSX.Element {
  const { row: r, said } = p;
  const back = !!said && !said.error;
  const off = !p.here || back;
  const short = r.summary || (r.question.length > LONG ? r.question.slice(0, LONG).trimEnd() + "..." : r.question);
  return (
    <li className="snoozed-row" data-gone={off} aria-label={`snoozed call ${r.id}`}>
      <div className="snoozed-words">
        <strong>{r.id}</strong> <span className="muted">from {r.from}</span>
        <div>{short}</div>
        {short !== r.question && (
          <details>
            <summary className="muted">whole question</summary>
            <div className="snoozed-whole">{r.question}</div>
          </details>
        )}
        <Tabled words={r.tabled} />
        <div className="muted" role={off || said ? "status" : undefined}>
          {said ? <span className={said.error ? "call-note-error" : undefined}>{said.text}</span> : p.here ? r.back : LEFT}
          {said?.error && p.here && <div>{r.back}</div>}
        </div>
      </div>
      {r.canReturn ? (
        // aria-disabled, not disabled: the keyboard stays on this row
        <button type="button" className="call-quiet" aria-disabled={off || p.busy} aria-label={`Bring back ${r.id}`} onClick={() => !off && !p.busy && p.onBack()}>
          {p.busy ? "Bringing back..." : "Bring back"}
        </button>
      ) : (
        <span className="muted">can't be brought back here</span>
      )}
    </li>
  );
}

function List(p: { rows: SnoozedCall[]; api: Api; onBack: () => void }): JSX.Element {
  const [said, setSaid] = useState<Record<string, Said>>({});
  const [busy, setBusy] = useState<Record<string, boolean>>({});
  const shown = useRef<SnoozedCall[]>([]);
  const live = new Map(p.rows.map((r) => [r.id, r]));
  const old = new Set(shown.current.map((r) => r.id));
  shown.current = [...shown.current.map((r) => live.get(r.id) ?? r), ...p.rows.filter((r) => !old.has(r.id))];

  const bring = async (r: SnoozedCall) => {
    setBusy((b) => ({ ...b, [r.id]: true }));
    let out: Said;
    try {
      out = { token: r.token, text: (await p.api.unsnooze(r.id, r.token)).text, error: false };
      p.onBack();
    } catch (e) {
      out = { token: r.token, text: errorNote(e), error: true };
    }
    setSaid((s) => ({ ...s, [r.id]: out }));
    setBusy((b) => ({ ...b, [r.id]: false }));
  };
  return (
    <ul className="call-tool-panel" aria-label="snoozed calls">
      {shown.current.length === 0 && <li className="muted">No snoozed calls.</li>}
      {shown.current.map((r) => {
        // What was said belongs to one snooze: a call that was snoozed anew since is a fresh row. A refusal stays.
        const s = said[r.id];
        const mine = s && (s.error || !live.has(r.id) || s.token === r.token) ? s : undefined;
        return <Row key={r.id} row={r} here={live.has(r.id)} said={mine} busy={!!busy[r.id]} onBack={() => void bring(r)} />;
      })}
    </ul>
  );
}

export function Snoozed(p: { tools: CallTools; api: Api; onBack?: () => void }): JSX.Element | null {
  const { snoozed, snoozedCalls } = p.tools;
  const [open, setOpen] = useState(false);
  if (!snoozed && !open) return null;
  return (
    <div className="snoozed">
      <button type="button" className="call-quiet" aria-expanded={open} title="Which calls are snoozed, and when each comes back" onClick={() => setOpen(!open)}>
        +{snoozed ?? 0} snoozed
      </button>
      {open &&
        (snoozedCalls ? (
          <List rows={snoozedCalls} api={p.api} onBack={() => p.onBack?.()} />
        ) : (
          <div className="call-note muted" role="status">
            {OLD_HUB}
          </div>
        ))}
    </div>
  );
}

/** What the last snooze did, kept after its card has gone. */
export function SnoozeSaid(p: { text: string | null; onClose: () => void }): JSX.Element | null {
  const box = useRef<HTMLDivElement>(null);
  // It lies over the foot of what scrolls: what gets the focus by Tab must stop above it.
  useLayoutEffect(() => {
    const scroller = box.current?.closest<HTMLElement>(".home-left, .pane-above"); // HOME's column, the CMD tab's cards
    if (!scroller) return;
    scroller.style.scrollPaddingBottom = `${box.current!.offsetHeight + 28}px`; // the column's own 20px and a gap
    return () => void (scroller.style.scrollPaddingBottom = "");
  }, [p.text]);
  if (!p.text) return null;
  return (
    <div ref={box} className="snooze-said" role="status">
      <span>{p.text}</span>
      <button type="button" className="call-quiet" aria-label="Close this note" onClick={p.onClose}>
        OK
      </button>
    </div>
  );
}
