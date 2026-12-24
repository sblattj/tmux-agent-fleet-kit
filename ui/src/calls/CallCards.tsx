// Open DECIDE calls as cards: one button per option, (rec) marked, and a free-form box. POST /calls/<id>/answer.
// The UI never writes the decisions log: the hub types the answer into DECIDE's pane (Q339). Snooze, and the row of
// buttons above the cards (CallTools), use the older decisions page's routes (#985). Owner: fe-compose.
import { useState, type JSX } from "react";
import type { Api } from "../api/client";
import type { AnswerBody, Call, CallTools } from "../api/types";
import { withVersion } from "../api/types";
import { callVersion, useDraft } from "../compose/drafts";
import { errorNote, unsentNote } from "../compose/errorNote";
import { LabelLine, LabelTag } from "./CallLabel";
import { useNoHover } from "../home/useNoHover";
import { CallToolbar } from "./CallToolbar";
import { Recheck } from "./Recheck";
import { useOnScreen } from "./onScreen";
import { Snoozed, SnoozeSaid } from "./Snoozed";
import { sameTopic, SnoozeUntil, useOutlive, type Later } from "./SnoozeUntil";
import { putOff } from "./putOff";
import { BACK, Tabled } from "../home/Tabled";
import "./calls.css";

export function Card(p: { call: Call; api: Api; group?: string[]; later?: Later; onSnoozed?: (text: string) => void }): JSX.Element {
  // The half-typed answer, its send and its note outlive the card (#992). A snooze does not: the card comes back unlocked.
  const draft = useDraft(p.api, "call:" + p.call.id);
  const { text, patch } = draft;
  const seen = useOnScreen<HTMLElement>(p.call.id, p.call.version);
  const [snoozing, setSnoozing] = useState(false);
  const [snoozeNote, setSnoozeNote] = useState<typeof draft.note>(null);
  const note = snoozeNote ?? draft.note;
  const refusedLate = useOutlive(p.call.id, snoozeNote?.error ? snoozeNote.text : null, p.onSnoozed);
  const pending = snoozing || draft.sending;
  const version = callVersion(p.call);
  const changed = !!text.trim() && draft.version !== version;
  const snooze = async () => {
    if (pending) return;
    setSnoozing(true);
    try {
      const r = await p.api.snooze(p.call.id, "1d");
      if (r.text && p.onSnoozed) p.onSnoozed(r.text);
      else setSnoozeNote({ text: `snoozed until ${new Date(r.snoozedUntil).toLocaleString()}`, error: false });
      // stays locked: the next poll takes the card off the list
    } catch (e) {
      setSnoozeNote({ text: errorNote(e), error: true });
      refusedLate(errorNote(e));
      setSnoozing(false);
    }
  };
  const until: Later["run"] = async (what, when) => {
    const r = await p.later!.run(what, when);
    if (r.ok && r.ids.includes(p.call.id)) setSnoozing(true); // locked until the next poll, as above
    return r;
  };
  const answer = async (body: AnswerBody) => {
    if (pending) return;
    setSnoozeNote(null);
    patch({ sending: true });
    try {
      const r = await p.api.answer(p.call.id, withVersion(body, p.call.version));
      patch({ note: { text: r.typed ? `typed ${r.typed}` : (r.detail ?? "sent"), error: false } });
      if ("text" in body) draft.clear(body.text);
    } catch (e) {
      patch({ note: { text: "text" in body ? unsentNote(e) : errorNote(e), error: true } });
    } finally {
      patch({ sending: false });
    }
  };
  const noHover = useNoHover();
  return (
    <article ref={seen} className="call-card" data-call={p.call.id} aria-label={`call ${p.call.id}`}>
      <header>
        <LabelTag label={p.call.callLabel} />{" "}
        <strong>{p.call.id}</strong> <span className="muted">from {p.call.from}</span>
        {p.call.sourceTag && <span className="call-source"> [{p.call.sourceTag}]</span>}
        {p.call.ageText && (
          // #140: how old the call is and when it was last refreshed; STALE past its TTL
          <span className={p.call.stale ? "call-age call-age-stale" : "call-age muted"} title={p.call.dueAt ? `stale at ${p.call.dueAt}` : undefined}>
            {" "}
            {p.call.ageText}
          </span>
        )}
      </header>
      <LabelLine label={p.call.callLabel} />
      {p.call.subject && <div className="call-subject muted">subject: {p.call.subject}</div>}
      {p.call.policy && (
        // #552: the policy row only prefilled the rec; the human still picks
        <div className="call-policy muted">
          policy: row {p.call.policy.row} ({p.call.policy.rule}),{" "}
          {p.call.policy.letter ? `prefilled ${p.call.policy.letter}` : `no option offers ${p.call.policy.action}`}
          {p.call.policy.body ? `, body: ${p.call.policy.body}` : ""}; nothing posts until you pick
        </div>
      )}
      <p>{p.call.question}</p>
      <Tabled words={p.call.tabled} title={BACK} />
      <Recheck call={p.call} />
      <div className="call-options">
        {p.call.options.map((o) => (
          // "(rec)" comes from the rec flag, never the position (#59).
          <button
            key={o.letter}
            type="button"
            className={o.rec ? "call-option call-option-rec" : "call-option"}
            data-rec={o.rec ? "true" : undefined}
            disabled={pending}
            title={o.downside ? `downside: ${o.downside}` : undefined}
            onClick={() => void answer({ letter: o.letter })}
          >
            {o.letter}) {o.text}
            {o.rec ? " (rec)" : ""}
          </button>
        ))}
      </div>
      {/* the button's title, for a finger that can't rest on it (#1078) */}
      {noHover && p.call.options.map((o) => o.downside && (
        <div key={o.letter} className="call-policy muted">
          downside of {o.letter}: {o.downside}
        </div>
      ))}
      <form
        className="call-freeform"
        onSubmit={(e) => {
          e.preventDefault();
          if (text.trim() && !changed) void answer({ text });
        }}
      >
        <input
          value={text}
          aria-label={`free-form answer to ${p.call.id}`}
          placeholder="free-form answer"
          onChange={(e) => draft.type(e.target.value, version)}
        />
        <button type="submit" disabled={pending || !text.trim() || changed}>
          Answer
        </button>
        {p.call.allow?.includes("snooze") && (
          <button
            type="button"
            className="call-quiet"
            disabled={pending}
            aria-label={`Snooze ${p.call.id} for 1 day`}
            title="hide this call for a day (DECIDE: snooze N 3h, mon 9am)"
            onClick={() => void snooze()}
          >
            Snooze 1d
          </button>
        )}
        {p.call.allow?.includes("snooze") && p.later && (
          <SnoozeUntil call={p.call} group={p.group ?? []} later={{ ...p.later, run: until }} disabled={pending} quiet="call-quiet" onRefused={draft.note?.error === false ? undefined : p.onSnoozed} />
        )}
      </form>
      {changed && (
        <div className="call-note call-note-error" role="alert">
          This call changed after you wrote this answer. Read it again.{" "}
          <button type="button" className="call-quiet" onClick={() => patch({ version })}>
            It still fits
          </button>
        </div>
      )}
      {note && (
        <div className={note.error ? "call-note call-note-error" : "call-note muted"} role="status">
          {note.text}
        </div>
      )}
    </article>
  );
}

export function CallCards(p: { calls: Call[]; api: Api; tools?: CallTools }): JSX.Element {
  const [said, setSaid] = useState<string | null>(null);
  const presets = p.tools?.snoozePresets;
  const later = presets && {
    presets,
    run: async (what: Parameters<Later["run"]>[0], when: string) => {
      const r = await putOff(p.api, what, when);
      if (r.ok) setSaid(r.text);
      return r;
    },
  };
  return (
    <div className="call-cards">
      {p.tools && <CallToolbar tools={p.tools} api={p.api} />}
      {p.tools && <Snoozed tools={p.tools} api={p.api} onBack={() => setSaid(null)} />}
      {p.calls.length === 0 && <div className="muted">No open calls.</div>}
      {p.calls.map((c) => (
        <Card key={c.id} call={c} api={p.api} group={sameTopic(c, p.calls)} later={later} onSnoozed={p.tools && setSaid} />
      ))}
      <SnoozeSaid text={said} onClose={() => setSaid(null)} />
    </div>
  );
}
