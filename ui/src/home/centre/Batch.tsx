// The review before several picks go out at once (#1078). It answers only what is plain: calls with one pick that nothing
// speaks against. Everything else is listed under "Left out" with its reason. The rows stand still while it is open: a call
// that changed or closed meanwhile stays in its place, unticked, and says so.
import { useMemo, useRef, useState, type JSX } from "react";
import type { Call } from "../../api/types";
import { errorNote } from "../../compose/errorNote";
import { splitBatch } from "../callFacts";
import { callKey, callSummary } from "../item";
import { isUnsure, surelyFailed } from "./sends";

/** The Enter that opened it must not send it. */
const OPENED_MS = 600;
/** The hub takes no more in one go. */
export const BATCH_MAX = 60;

let asked = 0;

export interface BatchAsk {
  /** each asking is a new review: an old one still shows the calls as they were then */
  no: number;
  title: string;
  ids: string[];
  seen: ReadonlyMap<string, { version: string | null; title: string }>;
}

export const askBatch = (title: string, ids: string[], calls: Call[]): BatchAsk => {
  const by = new Map(calls.map((c) => [c.id, c]));
  const seen = new Map(ids.flatMap((id) => (by.has(id) ? [[id, { version: by.get(id)!.version ?? null, title: callSummary(by.get(id)!) }] as const] : [])));
  return { no: ++asked, title, ids, seen };
};

/** What the hub said to a batch it did not take, or that it said nothing. */
export const batchTrouble = (e: unknown): string =>
  surelyFailed(e) && !isUnsure(e) ? errorNote(e) : `The hub did not reply, so these may or may not be on their way. Look at Answered on the right. (${errorNote(e)})`;

export function Batch(p: {
  ask: BatchAsk;
  calls: Call[];
  onAnswer(go: { call: Call; letter: string }[]): Promise<unknown>;
  onClose(): void;
  onOpen(key: string): void;
}): JSX.Element {
  const { ask } = p;
  const now = useMemo(() => splitBatch(ask.ids, p.calls, ask.seen), [ask, p.calls]);
  const first = useRef(now);
  const [off, setOff] = useState<ReadonlySet<string>>(new Set());
  const [state, setState] = useState<{ busy: boolean; error: string | null; done: boolean }>({ busy: false, error: null, done: false });
  const openedAt = useRef(performance.now());

  const live = new Map(now.go.map((g) => [g.call.id, g]));
  const why = new Map(now.out.map((o) => [o.id, o.why]));
  const go = first.current.go.flatMap((g) => (live.has(g.call.id) && !off.has(g.call.id) ? [live.get(g.call.id)!] : []));
  const sent = go.slice(0, BATCH_MAX);
  const send = async () => {
    if (state.busy || state.done || !sent.length || performance.now() - openedAt.current < OPENED_MS) return;
    setState({ busy: true, error: null, done: false });
    try {
      await p.onAnswer(sent.map((g) => ({ call: g.call, letter: g.pick.letter })));
    } catch (e) {
      setState({ busy: false, done: !surelyFailed(e) || isUnsure(e), error: batchTrouble(e) });
    }
  };
  return (
    <section className="item item-batch" data-kept="true" tabIndex={-1} aria-label={ask.title}>
      <div className="item-full">
        <div className="oc">
          <h2>{ask.title}</h2>
          <p className="item-dim">Both picks agree on these and nothing speaks against them. Untick any you'd rather read first.</p>
          {first.current.go.length === 0 && <p>None of these can be answered in one go. Open them one by one.</p>}
          <ul className="batch-list">
            {first.current.go.map((g) => {
              const id = g.call.id;
              const here = live.get(id);
              return (
                <li key={id} data-gone={!here || undefined}>
                  <label>
                    <input
                      type="checkbox"
                      checked={!!here && !off.has(id)}
                      disabled={!here || state.busy}
                      onChange={(e) => {
                        const next = new Set(off);
                        if (e.target.checked) next.delete(id);
                        else next.add(id);
                        setOff(next);
                      }}
                    />
                    <span className="oc-id">{id}</span>
                    <span className="batch-words">
                      {callSummary(g.call)}
                      <span className="item-dim">{here ? `${here.pick.letter}: ${here.pick.text}` : `Left out: it ${why.get(id) ?? "changed"}`}</span>
                      {here?.pick.downside && <span className="item-dim">Downside: {here.pick.downside}</span>}
                    </span>
                  </label>
                  <button type="button" className="btn-link" aria-label={`Read ${id}`} onClick={() => p.onOpen(callKey(id))}>
                    Read
                  </button>
                </li>
              );
            })}
          </ul>
          <div className="batch-foot">
            <button type="button" className="btn btn-main" autoFocus disabled={state.busy || state.done || !sent.length} onClick={() => void send()}>
              {state.busy ? "Sending..." : `Answer ${sent.length}`}
            </button>
            <button type="button" className="btn" onClick={p.onClose}>
              Cancel <kbd>esc</kbd>
            </button>
            {go.length > sent.length && <span className="item-dim">{BATCH_MAX} at a time; the rest stay in the list.</span>}
            {state.error && (
              <p className="item-warn" role="alert">
                {state.error}
              </p>
            )}
          </div>
          {first.current.out.length > 0 && (
            <>
              <h3>Left out, they need a look · {first.current.out.length}</h3>
              <ul className="batch-list batch-out">
                {first.current.out.map((o) => (
                  <li key={o.id}>
                    <button type="button" className="batch-open" disabled={!o.open} onClick={() => p.onOpen(callKey(o.id))}>
                      <span className="oc-id">{o.id}</span>
                      <span className="batch-words">{o.title}</span>
                      <span className="tag tag-warn">{o.why}</span>
                    </button>
                  </li>
                ))}
              </ul>
            </>
          )}
        </div>
      </div>
    </section>
  );
}
