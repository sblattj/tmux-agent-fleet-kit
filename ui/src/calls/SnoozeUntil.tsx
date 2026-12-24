// "Snooze until..." on a call (#1069): a few presets and a box that takes the desk's own words. The hub reads every one of
// them with the desk's parser; a time it can't read is said here and snoozes nothing. Owner: fe-compose.
import { useRef, useState, type JSX } from "react";
import type { Call } from "../api/types";
import { errorNote } from "../compose/errorNote";

/** One call, or the calls of a topic that are on the page. */
export type PutOff = { id: string } | { topic: string; ids: string[] };

/** ok false: nothing was snoozed, and `text` says why */
export type PutOffResult = { ok: boolean; text: string };

export interface Later {
  presets: string[];
  run(what: PutOff, when: string): Promise<PutOffResult>;
}

/** The open calls that share this one's topic and can be snoozed, this one included. */
export function sameTopic(call: Call, calls: Call[]): string[] {
  const topic = call.topic?.toLowerCase();
  return topic ? calls.filter((c) => c.topic?.toLowerCase() === topic && c.allow?.includes("snooze")).map((c) => c.id) : [];
}

export function SnoozeUntil(p: {
  call: Call;
  /** sameTopic() of the call */
  group: string[];
  later: Later;
  disabled?: boolean;
  /** the class of a quiet button where this stands */
  quiet: string;
}): JSX.Element {
  const { call: c, group, quiet } = p;
  const [open, setOpen] = useState(false);
  const [words, setWords] = useState("");
  const [all, setAll] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const many = group.length > 1;
  const opener = useRef<HTMLButtonElement>(null);
  const run = async (when: string) => {
    if (busy || p.disabled || !when.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const r = await p.later.run(all && many && c.topic ? { topic: c.topic, ids: group } : { id: c.id }, when.trim());
      if (r.ok) setOpen(false);
      else setError(r.text);
    } catch (e) {
      setError(errorNote(e));
    } finally {
      setBusy(false);
    }
  };
  const off = busy || p.disabled;
  return (
    <>
      <button ref={opener} type="button" className={quiet} aria-expanded={open} aria-label={`Snooze ${c.id} until...`} disabled={p.disabled} onClick={() => setOpen(!open)}>
        Snooze until...
      </button>
      {open && (
        <div
          className="snooze-until"
          role="group"
          aria-label={`when ${c.id} comes back`}
          onKeyDown={(e) => {
            if (e.key !== "Escape" || e.nativeEvent.isComposing) return;
            e.preventDefault();
            e.stopPropagation(); // only this, not the call it stands on
            setOpen(false);
            opener.current?.focus();
          }}
        >
          {p.later.presets.map((when) => (
            <button key={when} type="button" className={quiet} disabled={off} onClick={() => void run(when)}>
              {when}
            </button>
          ))}
          <input
            value={words}
            autoFocus
            aria-label={`snooze ${c.id} until`}
            aria-invalid={error !== null}
            placeholder="or 17:30, fri 2pm, 5d"
            onChange={(e) => {
              setWords(e.target.value);
              setError(null);
            }}
            onKeyDown={(e) => {
              if (e.key !== "Enter" || e.nativeEvent.isComposing) return;
              e.preventDefault(); // it stands inside the answer's form on a card
              void run(words);
            }}
          />
          <button type="button" className={quiet} disabled={off || !words.trim()} onClick={() => void run(words)}>
            {busy ? "Snoozing..." : "Snooze"}
          </button>
          {many && (
            <label>
              <input type="checkbox" checked={all} onChange={(e) => setAll(e.target.checked)} /> all {group.length} open calls about {c.topic}
            </label>
          )}
          {error && (
            <div className="call-note call-note-error" role="alert">
              {error}
            </div>
          )}
        </div>
      )}
    </>
  );
}
