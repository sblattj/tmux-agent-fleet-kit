// "Snooze until..." on a call (#1069): a few presets and a box that takes the desk's own words. The hub reads every one of
// them with the desk's parser; a time it can't read is said here and snoozes nothing. Owner: fe-compose.
import { useEffect, useRef, useState, type JSX } from "react";
import type { Call } from "../api/types";
import { errorNote } from "../compose/errorNote";

/** One call, or the calls of a topic that are on the page. */
export type PutOff = { id: string } | { topic: string; ids: string[] };

/** ok false: nothing was snoozed, and `text` says why. `ids`: what was snoozed, for a topic maybe not every call asked for. */
export type PutOffResult = { ok: boolean; text: string; ids: string[] };

/** A second click this soon after the picker opened is a double-click on the opener: the controls came under the pointer. */
const DOUBLE_MS = 600;

export interface Later {
  presets: string[];
  run(what: PutOff, when: string): Promise<PutOffResult>;
}

/** The open calls that share this one's topic and can be snoozed, this one included. */
export function sameTopic(call: Call, calls: Call[]): string[] {
  const topic = call.topic?.toLowerCase();
  return topic ? calls.filter((c) => c.topic?.toLowerCase() === topic && c.allow?.includes("snooze")).map((c) => c.id) : [];
}

/** A refusal often means the call was just answered, and then its card goes, with the words on it. Shown on the card while it
 *  stands (`text`), a refusal is said by `say` once the card has gone, also one that comes later than that (the returned fn). */
export function useOutlive(id: string, text: string | null, say?: (text: string) => void): (text: string) => void {
  const tell = (why: string) => say?.(why.includes(id) ? why : `${id} was not snoozed: ${why}`);
  const now = useRef({ text, tell });
  now.current = { text, tell };
  const gone = useRef(false);
  useEffect(() => {
    gone.current = false;
    return () => {
      gone.current = true;
      if (now.current.text) now.current.tell(now.current.text);
    };
  }, []);
  return (why) => {
    if (gone.current) now.current.tell(why);
  };
}

export function SnoozeUntil(p: {
  call: Call;
  /** sameTopic() of the call */
  group: string[];
  later: Later;
  disabled?: boolean;
  /** says a refusal whose card has gone */
  onRefused?: (text: string) => void;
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
  const openedAt = useRef(0);
  const refusedLate = useOutlive(c.id, error, p.onRefused);
  const refused = (text: string) => {
    setError(text);
    refusedLate(text);
  };
  const run = async (when: string) => {
    if (busy || p.disabled || !when.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const r = await p.later.run(all && many && c.topic ? { topic: c.topic, ids: group } : { id: c.id }, when.trim());
      if (r.ok) setOpen(false);
      else refused(r.text);
    } catch (e) {
      refused(errorNote(e));
    } finally {
      setBusy(false);
    }
  };
  const off = busy || p.disabled;
  return (
    <>
      <button
        ref={opener}
        type="button"
        className={quiet}
        aria-expanded={open}
        aria-label={`Snooze ${c.id} until...`}
        disabled={p.disabled}
        onClick={() => {
          openedAt.current = performance.now();
          setError(null);
          setOpen(!open);
        }}
      >
        Snooze until...
      </button>
      {open && (
        <div
          className="snooze-until"
          role="group"
          aria-label={`when ${c.id} comes back`}
          onClickCapture={(e) => {
            if (e.detail < 2 || performance.now() - openedAt.current > DOUBLE_MS) return;
            e.preventDefault();
            e.stopPropagation();
          }}
          onKeyDown={(e) => {
            if (e.nativeEvent.isComposing) return;
            // it stands inside the answer's form on a card, which Enter in a box or on the tick box would send
            if (e.key === "Enter" && e.target instanceof HTMLInputElement) e.preventDefault();
            if (e.key !== "Escape") return;
            e.preventDefault();
            e.stopPropagation(); // only this, not the call it stands on
            setError(null);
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
