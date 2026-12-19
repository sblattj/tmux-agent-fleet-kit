// Left column, top: the open calls, one line each, with the asker's rec as a button (#989). Owner: left.
// A rec click answers through POST /calls/<id>/answer with the version on screen; the hub refuses a stale one. It
// types into DECIDE's pane, so this panel says "sent", never "answered". Anything that makes a one-click answer unsafe
// (no rec, no version, past its TTL, not open to a pick) turns the rec into a way to open the full card.
import { useEffect, useId, useLayoutEffect, useRef, useState, type JSX } from "react";
import type { Api } from "../../api/client";
import { ApiError, STALE_VERSION, withVersion, type Call, type CallOption, type CallsState } from "../../api/types";
import { errorNote } from "../../compose/errorNote";
import { Panel } from "../Panel";
import "./left.css";

/** A mouse click this soon after the rows moved was aimed at what stood there before, so it sends nothing. */
export const MOVED_MS = 600;

export interface WaitingProps {
  calls: CallsState | null;
  api: Pick<Api, "answer">;
  /** the call whose card is open in the centre */
  selected?: string | null;
  onOpenCall(id: string): void;
  /** the list on screen is out of date: read the calls again now */
  onStale(): void;
}

/** Why the rec can't be sent in one click; null when it can. */
function holdReason(call: Call): string | null {
  if (call.stale) return "out of date";
  if (!call.version || (call.allow && !call.allow.includes("pick"))) return "needs a look";
  return null;
}

/** "sending" while the request runs, "sent" when typed, "unsure" when the hub never replied. */
type Sent = { version: string; state: "sending" | "sent" | "unsure"; typed: string };

function Tip(p: { id: string; call: Call; rec: CallOption | undefined; at: DOMRect }): JSX.Element {
  // Beside the row when there is room, else under it, so it never covers the other rows' buttons on a wide window.
  const width = Math.min(420, window.innerWidth - 24);
  const beside = p.at.right + 8 + width <= window.innerWidth;
  const left = beside ? p.at.right + 8 : 12;
  const top = beside ? p.at.top : p.at.bottom + 4;
  const low = top > window.innerHeight * 0.6;
  const place = low ? { bottom: window.innerHeight - (beside ? p.at.bottom : p.at.top - 4) } : { top };
  return (
    <div id={p.id} role="tooltip" className="wait-tip" style={{ left, width, ...place }}>
      <div className="wait-tip-q">{p.call.question}</div>
      {p.rec && (
        <div>
          rec: {p.rec.letter}) {p.rec.text}
          {p.rec.downside ? ` (downside: ${p.rec.downside})` : ""}
        </div>
      )}
      <div className="muted">
        {p.call.id} from {p.call.from}
        {p.call.ageText ? `, ${p.call.ageText}` : ""}
      </div>
    </div>
  );
}

export function Waiting(p: WaitingProps): JSX.Element {
  const calls = p.calls?.calls ?? [];
  const uid = useId();
  const [sent, setSent] = useState<Record<string, Sent>>({});
  const locks = useRef<Record<string, string>>({}); // call id -> version sent; set before the request, unlike state
  const [note, setNote] = useState<{ text: string; error: boolean } | null>(null);
  const [tip, setTip] = useState<{ id: string; at: DOMRect } | null>(null);
  const list = useRef<HTMLUListElement>(null);
  const focused = useRef<{ id: string; index: number } | null>(null);

  // When a row already on screen moves or changes, remember when: see MOVED_MS. Rows added at the end move nothing.
  const rows = calls.map((c) => `${c.id} ${c.version ?? ""}`);
  const rowsKey = rows.join("\n");
  const before = useRef(rows);
  const movedAt = useRef(-Infinity);
  useLayoutEffect(() => {
    const old = before.current;
    before.current = rows;
    if (old.some((r, i) => rows[i] !== r)) movedAt.current = performance.now();
    // The focused row is gone: go on from the question in its place. Never a rec, where a second Enter would answer.
    const f = focused.current;
    if (f && document.activeElement === document.body && !calls.some((c) => c.id === f.id)) {
      focused.current = null;
      list.current?.querySelectorAll<HTMLElement>(".wait-q")[Math.min(f.index, calls.length - 1)]?.focus();
    }
  }, [rowsKey]);

  // A call that left the list, or came back changed, is no longer the one that was sent.
  useEffect(() => {
    const live = new Set(rows);
    for (const [id, v] of Object.entries(locks.current)) if (!live.has(`${id} ${v}`)) delete locks.current[id];
    setSent((s) => {
      const keep = Object.entries(s).filter(([id, x]) => live.has(`${id} ${x.version}`));
      return keep.length === Object.keys(s).length ? s : Object.fromEntries(keep);
    });
  }, [rowsKey]);

  const send = async (call: Call, rec: CallOption, version: string) => {
    if (locks.current[call.id] === version) return;
    locks.current[call.id] = version;
    const typed = call.num + rec.letter;
    const mark = (state: Sent["state"], as = typed) => {
      if (locks.current[call.id] === version) setSent((s) => ({ ...s, [call.id]: { version, state, typed: as } }));
    };
    const unlock = () => {
      if (locks.current[call.id] === version) delete locks.current[call.id];
      setSent(({ [call.id]: _gone, ...rest }) => rest);
    };
    mark("sending");
    setNote({ text: `${call.id}: sending ${typed}...`, error: false });
    try {
      const r = await p.api.answer(call.id, withVersion({ letter: rec.letter }, version));
      if (!r.ok) {
        unlock();
        setNote({ text: `${call.id} was not sent. ${r.detail ?? ""}`.trim(), error: true });
        return;
      }
      mark("sent", r.typed ?? typed);
      setNote({ text: `${call.id}: sent ${r.typed ?? typed} (${rec.text}) to DECIDE.`, error: false });
    } catch (e) {
      if (!(e instanceof ApiError)) {
        mark("unsure");
        setNote({ text: `${call.id}: the hub did not reply, so ${typed} may or may not have been sent. Check DECIDE.`, error: true });
        return;
      }
      unlock();
      if (e.error === STALE_VERSION) {
        setNote({ text: `${call.id} changed or was answered since you saw it. Nothing was sent; read it again.`, error: true });
        p.onStale();
      } else if (e.error === "no_call") {
        setNote({ text: `${call.id} is no longer open. Nothing was sent.`, error: true });
        p.onStale();
      } else {
        setNote({ text: `${call.id} was not sent. ${errorNote(e)}`, error: true });
      }
    }
  };

  const tipCall = tip && calls.find((c) => c.id === tip.id);
  const tipId = `${uid}-tip`;
  const showTip = (id: string, el: Element) => setTip({ id, at: el.getBoundingClientRect() });

  return (
    <Panel
      label="Waiting on you"
      count={p.calls ? calls.length : null}
      cmd="fleet decisions lr"
      note={!p.calls ? "Loading calls..." : calls.length === 0 ? "Nothing is waiting on you." : null}
    >
      <ul className="left-list" ref={list} onScroll={() => setTip(null)}>
        {calls.map((c, index) => {
          const rec = c.options.find((o) => o.rec);
          const hold = holdReason(c);
          const was = sent[c.id]?.version === c.version ? sent[c.id] : undefined;
          const live = !!rec && !hold && !was;
          const described = tipCall?.id === c.id ? tipId : undefined;
          const label = was
            ? `Open ${c.id}, ${was.state === "sending" ? "sending" : was.state === "sent" ? "sent" : "maybe sent"} ${was.typed}`
            : !rec
              ? `Open ${c.id} to answer it, no recommendation`
              : hold
                ? `Open ${c.id} to answer it, ${hold}. Recommended ${rec.letter}: ${rec.text}`
                : `Answer ${c.id} with ${rec.letter}: ${rec.text} (recommended)`;
          return (
            <li
              key={c.id}
              className="wait-row"
              data-waiting={c.id}
              onMouseEnter={(e) => showTip(c.id, e.currentTarget)}
              onMouseLeave={() => setTip(null)}
              onFocus={(e) => {
                focused.current = { id: c.id, index };
                showTip(c.id, e.currentTarget);
              }}
              onBlur={(e) => {
                if (e.currentTarget.contains(e.relatedTarget)) return;
                focused.current = null;
                setTip(null);
              }}
              onKeyDown={(e) => {
                if (e.key === "Escape" && tip) {
                  e.stopPropagation();
                  setTip(null);
                }
              }}
            >
              <button
                type="button"
                className="wait-q"
                aria-label={`Open ${c.id}: ${c.question}`}
                aria-current={p.selected === c.id ? "true" : undefined}
                aria-describedby={described}
                onClick={() => p.onOpenCall(c.id)}
              >
                {c.question}
              </button>
              <button
                type="button"
                className={live ? "wait-rec wait-rec-live" : "wait-rec"}
                aria-label={label}
                aria-describedby={described}
                onClick={(e) => {
                  // The lock, not the last render, decides: two clicks can land before React draws the first.
                  if (was?.state === "sending" || (live && locks.current[c.id] === c.version)) return;
                  if (!live) return p.onOpenCall(c.id);
                  // detail is 0 for a key press, which follows the focused row and so can't hit the wrong one.
                  if (e.detail > 0 && performance.now() - movedAt.current < MOVED_MS) {
                    setNote({ text: "The list just moved. Nothing was sent; click again.", error: false });
                    return;
                  }
                  void send(c, rec, c.version!);
                }}
              >
                <span className="wait-rec-text">
                  {was ? `${was.state === "unsure" ? "sent?" : was.state} ${was.typed}` : (rec?.text ?? "no rec")}
                </span>
                {live && <span aria-hidden="true">→</span>}
              </button>
            </li>
          );
        })}
      </ul>
      <div className={note?.error ? "left-note left-note-error" : "left-note muted"} role="status">
        {note?.text}
      </div>
      {tip && tipCall && <Tip id={tipId} call={tipCall} rec={tipCall.options.find((o) => o.rec)} at={tip.at} />}
    </Panel>
  );
}
