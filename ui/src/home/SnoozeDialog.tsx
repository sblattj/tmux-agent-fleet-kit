// "Snooze until" for one call or several (#1078): the hub's own return times on the keys 1 to 5, and a box that takes any
// time. The hub reads the words; a time it can't read or that has passed is said here and snoozes nothing.
import { useState, type JSX } from "react";
import { errorNote } from "../compose/errorNote";
import { Dialog } from "./Dialog";

export function SnoozeDialog(p: {
  ids: string[];
  /** the other open calls of its area, itself included, when it is one call */
  group?: { area: string; ids: string[] };
  /** missing on a hub that takes only a day */
  presets?: string[];
  /** null: done; else why nothing was snoozed */
  run(ids: string[], when: string): Promise<string | null>;
  onClose(): void;
}): JSX.Element {
  const [words, setWords] = useState("");
  const [all, setAll] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const many = (p.group?.ids.length ?? 0) > 1;
  const ids = all && p.group ? p.group.ids : p.ids;
  const times = (p.presets?.length ? p.presets : ["1d"]).slice(0, 9);
  const go = async (when: string) => {
    if (busy || !when.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const no = await p.run(ids, when.trim());
      if (no === null) return p.onClose();
      setError(no);
    } catch (e) {
      setError(errorNote(e));
    }
    setBusy(false);
  };
  return (
    <Dialog
      title={ids.length === 1 ? `Snooze ${ids[0]} until` : all && p.group ? `Snooze all ${ids.length} in ${p.group.area} until` : `Snooze ${ids.length} calls until`}
      onClose={p.onClose}
      onKey={(e) => {
        if (e.target instanceof HTMLInputElement && e.target.type !== "checkbox") return;
        const when = /^[1-9]$/.test(e.key) && !e.repeat && !e.metaKey && !e.ctrlKey && !e.altKey ? times[Number(e.key) - 1] : undefined;
        if (when) void go(when);
      }}
    >
      <div className="snooze-times">
        {times.map((when, i) => (
          <button key={when} type="button" className="btn" disabled={busy} aria-label={when} onClick={() => void go(when)}>
            <span>{when}</span> <kbd>{i + 1}</kbd>
          </button>
        ))}
      </div>
      {p.presets && (
        <div className="snooze-any">
          <input
            value={words}
            aria-label="Any other time"
            aria-invalid={error !== null}
            placeholder="or 17:30, fri 2pm, 5d"
            onChange={(e) => {
              setWords(e.target.value);
              setError(null);
            }}
            onKeyDown={(e) => {
              if (e.key !== "Enter" || e.repeat || e.nativeEvent.isComposing) return;
              e.preventDefault();
              void go(words);
            }}
          />
          <button type="button" className="btn btn-main" disabled={busy || !words.trim()} onClick={() => void go(words)}>
            {busy ? "Snoozing..." : "Snooze"}
          </button>
        </div>
      )}
      {many && (
        <label className="snooze-all">
          <input type="checkbox" checked={all} onChange={(e) => setAll(e.target.checked)} /> All {p.group!.ids.length} open calls in {p.group!.area}
        </label>
      )}
      {error && (
        <p className="item-warn" role="alert">
          {error}
        </p>
      )}
      <button type="button" className="btn btn-quiet" onClick={p.onClose}>
        Cancel <kbd>esc</kbd>
      </button>
    </Dialog>
  );
}
