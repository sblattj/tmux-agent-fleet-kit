// One quiet row above the call cards (#985): Refresh all, its results, Retry for relays that did not arrive, and Notify.
// They do what the older decisions page does, through its routes (/decide/api/*). The row hides on a hub that does not
// send the fields. Owner: fe-compose.
import { useEffect, useState, type JSX } from "react";
import type { Api } from "../api/client";
import type { CallTools, RefreshRow, RefreshState, RetryRow } from "../api/types";
import { errorNote } from "../compose/errorNote";
import { askToNotify } from "./notify";

type Note = { text: string; error: boolean } | null;

function NoteLine(p: { note: Note }): JSX.Element | null {
  if (!p.note) return null;
  return (
    <div className={p.note.error ? "call-note call-note-error" : "call-note muted"} role="status">
      {p.note.text}
    </div>
  );
}

function Retry(p: { row: RetryRow; api: Api; onNote: (n: Note) => void }): JSX.Element {
  const [pending, setPending] = useState(false);
  const retry = async () => {
    if (pending) return;
    setPending(true);
    try {
      const r = await p.api.retryRelay(p.row.id);
      p.onNote({ text: `${r.id}: ${r.status === "failed" ? "relay FAILED again" : r.status}`, error: r.status === "failed" });
    } catch (e) {
      p.onNote({ text: `${p.row.id}: ${errorNote(e)}`, error: true });
    } finally {
      setPending(false);
    }
  };
  const to = p.row.relayedTo.join(", ");
  return (
    <li className="call-tool-row">
      <strong>{p.row.id}</strong>
      <span className="call-tool-text" title={p.row.question}>
        {p.row.verbatim}
        {to && <span className="muted"> to {to}</span>}
      </span>
      <span className={p.row.badge === "failed" ? "call-relay-failed" : "muted"}>
        {p.row.badge === "failed" ? "relay FAILED" : "queued"}
      </span>
      <button type="button" className="call-quiet" disabled={pending} aria-label={`Retry ${p.row.id}`} onClick={() => void retry()}>
        Retry
      </button>
    </li>
  );
}

/** One found answer. B takes a choose click, then a confirm click; the hub enforces both. */
function Found(p: { row: RefreshRow; api: Api; reload: () => Promise<void> }): JSX.Element {
  const { row } = p;
  const [pending, setPending] = useState(false);
  const [note, setNote] = useState<Note>(null);
  const act = async (fn: () => Promise<unknown>) => {
    if (pending) return;
    setPending(true);
    try {
      await fn();
      setNote(null);
      await p.reload();
    } catch (e) {
      setNote({ text: errorNote(e), error: true });
    } finally {
      setPending(false);
    }
  };
  const locked = pending || row.state !== "pending";
  const state = row.state === "applied" ? "applied" : row.choice ? `chose ${row.choice}` : "unapproved: stays open";
  return (
    <li className="call-found" aria-label={`found answer for ${row.id}`}>
      <div>
        <strong>{row.id}</strong> <span className="muted">from {row.from}</span> {row.question}
      </div>
      <div className="muted">
        {row.b.kind} from {row.b.source}
        {row.b.at ? ` (${row.b.at})` : ""}
      </div>
      <q className="call-quote">{row.b.quote}</q>
      <div className="call-tool-bar">
        <button type="button" className="call-quiet" disabled={locked} aria-pressed={row.choice === "A"}
                onClick={() => void act(() => p.api.refreshChoose(row.id, "A"))}>
          Keep A: stays open
        </button>
        <button type="button" className="call-quiet" disabled={locked} aria-pressed={row.choice === "B"}
                onClick={() => void act(() => p.api.refreshChoose(row.id, "B"))}>
          Use B: this answer
        </button>
        <button type="button" className="call-quiet" disabled={locked || row.choice !== "B"}
                onClick={() => void act(() => p.api.refreshConfirm(row.id))}>
          Confirm B
        </button>
        <span className="muted">{state}</span>
      </div>
      <NoteLine note={note} />
    </li>
  );
}

function resultsLine(r: RefreshState): string {
  if (!r.at) return "no refresh yet: press Refresh all";
  const errors = r.errors?.length ? `, errors: ${r.errors.join("; ")}` : "";
  return `ran ${r.at}, ${r.rows.length} found, ungrounded: ${r.ungrounded ?? 0}${errors}`;
}

export function CallToolbar(p: { tools: CallTools; api: Api }): JSX.Element | null {
  const { snoozed, notify, retries } = p.tools;
  const [panel, setPanel] = useState<"retries" | "results" | null>(null);
  const [results, setResults] = useState<RefreshState | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [note, setNote] = useState<Note>(null);
  const none = !retries?.length;
  useEffect(() => {
    if (none) setPanel((v) => (v === "retries" ? null : v));
  }, [none]);

  if (notify === undefined) return null; // an older hub

  const load = async () => setResults(await p.api.refreshResults());
  const showResults = async () => {
    if (panel === "results") return setPanel(null);
    try {
      await load();
      setPanel("results");
      setNote(null);
    } catch (e) {
      setNote({ text: errorNote(e), error: true });
    }
  };
  const refresh = async () => {
    if (refreshing) return;
    setRefreshing(true);
    try {
      setResults(await p.api.refreshAll());
      setPanel("results");
      setNote(null);
    } catch (e) {
      setNote({ text: errorNote(e), error: true });
    } finally {
      setRefreshing(false);
    }
  };
  return (
    <div className="call-tools" role="group" aria-label="call tools">
      <div className="call-tool-bar">
        <button type="button" className="call-quiet" disabled={refreshing} onClick={() => void refresh()}
                title="Ask every live lane to re-sync, then look for answers given elsewhere">
          {refreshing ? "Refreshing..." : "Refresh all"}
        </button>
        <button type="button" className="call-quiet" aria-expanded={panel === "results"} onClick={() => void showResults()}
                title="What the last Refresh all found">
          Results
        </button>
        <button type="button" className="call-quiet" title="Desktop notifications for new calls"
                onClick={() => void askToNotify(notify).then(setNote)}>
          Notify
        </button>
        {!none && (
          <button type="button" className="call-quiet call-retries" aria-expanded={panel === "retries"}
                  title="Answers that did not reach their lane"
                  onClick={() => setPanel(panel === "retries" ? null : "retries")}>
            {retries!.length} to retry
          </button>
        )}
        {!!snoozed && <span className="muted">+{snoozed} snoozed</span>}
      </div>
      <NoteLine note={note} />
      {panel === "retries" && !none && (
        <ul className="call-tool-panel" aria-label="relays to retry">
          {retries!.map((r) => (
            <Retry key={r.id} row={r} api={p.api} onNote={setNote} />
          ))}
        </ul>
      )}
      {panel === "results" && results && (
        <div className="call-tool-panel" role="region" aria-label="refresh results">
          <div className="muted">{resultsLine(results)}</div>
          <ul>
            {results.rows.map((r) => (
              <Found key={r.id} row={r} api={p.api} reload={load} />
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
