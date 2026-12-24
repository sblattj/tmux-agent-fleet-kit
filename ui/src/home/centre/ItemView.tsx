// One call or draft over the chat, above the message box (#989). At the top the whole text; next to the box a short
// version with the options and the recommended one. A quick look (`kept` false) has no button at all. Once kept open, an
// option answers with the version on screen, so the hub refuses a call that changed since, and one version is answered
// once (answers.ts). A draft has no way to be sent from here: one button only writes "send N" in the box, the other puts the draft away for a day.
import { useEffect, useImperativeHandle, useRef, useState, type JSX, type ReactNode, type Ref } from "react";
import { isUnsupported } from "../../api/client";
import type { Call, CallOption, DecisionRow, DraftRow, DraftText } from "../../api/types";
import { LabelLine, LabelTag } from "../../calls/CallLabel";
import { useOnScreen } from "../../calls/onScreen";
import { errorNote } from "../../compose/errorNote";
import { SnoozeUntil, type Later } from "../../calls/SnoozeUntil";
import { answerOnce, answerState, useAnswers, type Post } from "../answers";
import { addressed, byHand, callSummary, copyWords, optionText, type Item } from "../item";
import { oneLine, sendText } from "../right/format";
import "./item.css";

/** A click this soon after the call changed on screen was aimed at the old one. */
export const CHANGED_MS = 600;

export interface ItemViewProps {
  item: Item;
  /** false: a quick look, gone when the mouse leaves */
  kept: boolean;
  /** the desk the message box writes to */
  desk: string;
  /** what is in the message box now */
  text: string;
  boxRef?: Ref<HTMLElement>;
  onClose(): void;
  post: Post;
  /** snoozes it, says so and closes this view */
  onSnooze: Later["run"];
  /** the return times to offer; missing on a hub that has none (#1069) */
  snoozePresets?: string[];
  /** the open calls of the same topic, this one included */
  sameTopic?: string[];
  /** missing on a hub that can't snooze a draft */
  onSnoozeDraft?(id: string): Promise<{ snoozedUntil: string }>;
  readDraft(id: string): Promise<DraftText>;
  /** put "Q901:" in front of the box's text; false when it already names something else */
  onAddress(name: string): boolean;
  /** put "send 3" in the box; false when the human's own words are there */
  onFill(text: string): boolean;
}

const firstRec = (options: CallOption[]) => [...options.filter((o) => o.rec), ...options.filter((o) => !o.rec)];

function Frame(p: {
  name: string;
  from?: string | null;
  view: ItemViewProps;
  /** the open call it draws; none for a closed or answered one */
  open?: Call;
  full: ReactNode;
  children: ReactNode;
}): JSX.Element {
  const { kept, onClose, boxRef } = p.view;
  const box = useOnScreen<HTMLElement>(p.open?.id ?? null, p.open?.version);
  useImperativeHandle(boxRef, () => box.current!, [box]);
  return (
    <section ref={box} className="item" tabIndex={-1} data-kept={kept} aria-label={kept ? `${p.name} in full` : `${p.name}, quick look`}>
      <header className="item-top">
        <LabelTag label={p.open?.callLabel} />
        <h2>{p.name}</h2>
        {p.from && <span className="item-dim">from {p.from}</span>}
        <span className="item-grow" />
        {kept ? (
          <button type="button" className="item-quiet" onClick={onClose}>
            Close <kbd>esc</kbd>
          </button>
        ) : (
          <span className="item-dim">click or Enter keeps it open</span>
        )}
      </header>
      {/* both parts can scroll, so both can be reached with the keyboard */}
      <div className="item-full" tabIndex={kept ? 0 : -1} role="group" aria-label="Full text">
        <LabelLine label={p.open?.callLabel} />
        {p.full}
      </div>
      <div className="item-short" tabIndex={kept ? 0 : -1} role="group" aria-label="In short">
        <span className="item-label">In short</span>
        {p.children}
      </div>
    </section>
  );
}

function FullCall(p: { call: Call }): JSX.Element {
  const c = p.call;
  return (
    <>
      <p className="item-words">{c.question}</p>
      {c.options.length > 0 && (
        <ul className="item-options-full">
          {c.options.map((o) => (
            <li key={o.letter}>
              <b>{o.letter})</b> {o.text}
              {o.rec && <span className="item-rec"> (recommended)</span>}
              {o.impact && <div className="item-dim">What happens: {o.impact}</div>}
              {o.downside && <div className="item-dim">Downside: {o.downside}</div>}
            </li>
          ))}
        </ul>
      )}
      <p className={c.stale ? "item-warn" : "item-dim"}>{[c.ageText, c.subject && `about ${c.subject}`].filter(Boolean).join(", ")}</p>
      {c.policy && (
        <p className="item-dim">
          policy: row {c.policy.row} ({c.policy.rule}),{" "}
          {c.policy.letter ? `prefilled ${c.policy.letter}` : `no option offers ${c.policy.action}`}
          {c.policy.body ? `, body: ${c.policy.body}` : ""}; nothing posts until you pick
        </p>
      )}
    </>
  );
}

function OpenCall(p: { call: Call; view: ItemViewProps }): JSX.Element {
  const { call: c, view: v } = p;
  useAnswers();
  const s = answerState(c);
  const [note, setNote] = useState<{ text: string; error: boolean } | null>(null);
  const [snoozing, setSnoozing] = useState(false);

  // A call that changes while it is open says so, and a click already on its way to the old text does nothing.
  const version = useRef(c.version);
  const changedAt = useRef(-Infinity);
  const [changed, setChanged] = useState(false);
  useEffect(() => {
    if (version.current === c.version) return;
    version.current = c.version;
    changedAt.current = performance.now();
    setChanged(true);
    setNote(null);
  }, [c.version]);

  const closed = c.allow !== undefined && !c.allow.includes("pick");
  const unchecked = !c.version;
  const locked = s.phase !== "free";
  const pick = async (o: CallOption) => {
    if (closed || unchecked) return;
    if (performance.now() - changedAt.current < CHANGED_MS) {
      setNote({ text: "This call just changed. Nothing was sent; read it again.", error: true });
      return;
    }
    setNote(null);
    await answerOnce(c, o.letter, v.post);
  };
  const snooze = async () => {
    setSnoozing(true);
    try {
      setNote({ text: (await v.onSnooze({ id: c.id }, "1d")).text, error: false });
    } catch (e) {
      setNote({ text: errorNote(e), error: true });
      setSnoozing(false);
    }
  };

  const other = addressed(v.text);
  const said = note ?? (s.note ? { text: s.note, error: s.error } : null);
  const rec = c.options.find((o) => o.rec);
  return (
    <Frame name={c.id} from={c.from} view={v} open={c} full={<FullCall call={c} />}>
      <p className="item-sum two-lines" title={oneLine(c.question)}>{callSummary(c)}</p>
      <div className="item-options">
        {firstRec(c.options).map((o) => {
          const words = (
            <span className="two-lines">
              {o.letter}) {o.text}
              {o.rec ? " (recommended)" : ""}
            </span>
          );
          return v.kept ? (
            <button
              key={o.letter}
              type="button"
              className={o.rec ? "item-option item-option-rec" : "item-option"}
              disabled={locked || closed || unchecked || snoozing}
              title={o.text}
              onClick={() => void pick(o)}
            >
              {words}
            </button>
          ) : (
            <span key={o.letter} className={o.rec ? "item-option item-option-rec" : "item-option"}>
              {words}
            </span>
          );
        })}
      </div>
      {rec?.downside && <p className="item-dim two-lines">Downside of the recommended one: {rec.downside}</p>}
      {changed && !locked && <p className="item-warn">This call changed while it was open. Read it again before you answer.</p>}
      {closed && <p className="item-warn">The facts behind this call changed, so it can't be picked here.</p>}
      {!closed && unchecked && <p className="item-warn">This call can't be checked for changes, so its buttons are off. Answer in the box.</p>}
      {said && (
        <p className={said.error ? "item-warn" : "item-dim"} role="status">
          {said.text}
        </p>
      )}
      {other && other !== c.num && (
        <p className="item-warn" role="status">
          The box below starts with {other}, so it answers call {other}, not this one.
        </p>
      )}
      {v.kept && (
        <div className="item-foot">
          <Address name={c.id} label={`Answer ${c.id} in my own words`} view={v} />
          {c.allow?.includes("snooze") && (
            <button type="button" className="item-quiet" disabled={snoozing || locked} onClick={() => void snooze()}>
              Snooze 1d
            </button>
          )}
          {c.allow?.includes("snooze") && v.snoozePresets && (
            <SnoozeUntil call={c} group={v.sameTopic ?? []} later={{ presets: v.snoozePresets, run: v.onSnooze }} disabled={snoozing || locked} quiet="item-quiet" />
          )}
        </div>
      )}
    </Frame>
  );
}

/** Writes the item's name in the box. The box goes to the desk as it reads, so the name there is what it answers. */
function Address(p: { name: string; label: string; view: ItemViewProps }): JSX.Element {
  const [left, setLeft] = useState(false);
  return (
    <>
      <button type="button" className="item-quiet" onClick={() => setLeft(!p.view.onAddress(p.name))}>
        {p.label}
      </button>
      <span className="item-dim">{left ? "The box already names something else, so it was left alone." : `The box goes to ${p.view.desk} as you typed it.`}</span>
    </>
  );
}

function Closed(p: { call: Call; view: ItemViewProps }): JSX.Element {
  return (
    <Frame name={p.call.id} from={p.call.from} view={p.view} full={<FullCall call={p.call} />}>
      <p className="item-sum two-lines">{callSummary(p.call)}</p>
      <p className="item-warn" role="status">
        {p.call.id} is no longer open, so it can't be answered here.
      </p>
    </Frame>
  );
}

function Answered(p: { row: DecisionRow; view: ItemViewProps }): JSX.Element {
  const d = p.row;
  const picked = d.options?.find((o) => o.letter === d.pick);
  const full = (
    <>
      <p className="item-words">{d.question}</p>
      {!!d.options?.length && (
        <ul className="item-options-full">
          {d.options.map((o) => (
            <li key={o.letter}>
              <b>{o.letter})</b> {optionText(o)}
              {o.letter === d.pick && <span className="item-rec"> (your pick)</span>}
              {o.rec && <span className="item-dim"> (recommended)</span>}
              {o.downside && <div className="item-dim">Downside: {o.downside}</div>}
            </li>
          ))}
        </ul>
      )}
      <p>
        <span className="item-dim">Your answer:</span> <span className="item-words">{d.answer || d.pick || d.kind}</span>
      </p>
    </>
  );
  return (
    <Frame name={d.id} from={d.asker} view={p.view} full={full}>
      <p className="item-sum two-lines">{callSummary(d)}</p>
      <p className="item-dim two-lines">
        Answered{d.pick ? `: ${d.pick}${picked ? `) ${optionText(picked)}` : ""}` : ""}. {d.kind === "pick" || !d.answer ? "" : oneLine(d.answer)}
      </p>
      {p.view.kept && (
        <div className="item-foot">
          <Address name={d.id} label={`Write about ${d.id}`} view={p.view} />
        </div>
      )}
    </Frame>
  );
}

type Read = { text: DraftText | null; note: string | null; old: boolean };

/** The whole draft, read when it is shown, when it is kept open and when its card changes. */
function useDraftText(d: DraftRow, v: ItemViewProps): Read {
  const [st, setSt] = useState<Read>({ text: null, note: null, old: false });
  const read = useRef(v.readDraft);
  read.current = v.readDraft;
  useEffect(() => {
    let gone = false;
    read.current(d.id).then(
      (text) => !gone && setSt({ text, note: text.withheld ? text.withheld.why : null, old: false }),
      (e: unknown) => !gone && setSt({ text: null, note: isUnsupported(e) ? null : errorNote(e), old: isUnsupported(e) }),
    );
    return () => {
      gone = true;
    };
  }, [d.id, d.number, d.line, d.state, v.kept]);
  return st;
}

function Draft(p: { draft: DraftRow; gone: boolean; view: ItemViewProps }): JSX.Element {
  const { draft: d, view: v } = p;
  const [left, setLeft] = useState(false);
  const [snooze, setSnooze] = useState<{ busy: boolean; failed: string | null }>({ busy: false, failed: null });
  const putAway = async (run: NonNullable<ItemViewProps["onSnoozeDraft"]>) => {
    setSnooze({ busy: true, failed: null });
    try {
      await run(d.id); // it closes this view
    } catch (e) {
      setSnooze({ busy: false, failed: errorNote(e) });
    }
  };
  const whole = useDraftText(d, v);
  const t = whole.text?.withheld ? null : whole.text;
  // Only the number of the card that shows this very text may be typed from here. An older hub knows just the row's.
  const copy = byHand(d) || t?.way === "copy";
  const fill = p.gone || copy ? null : sendText(whole.old ? d.number : t?.number);
  const full = (
    <>
      {whole.note && (
        <p className="item-warn" role="status">
          The whole text can't be shown: {whole.note}
        </p>
      )}
      <p className="item-words">{t?.text || d.line || (t || whole.note ? "" : whole.old ? "This hub does not show the text of a draft, only what is below." : "Loading the text...")}</p>
      {!!t?.maskedCount && <p className="item-dim">Passwords or keys hidden in this text: {t.maskedCount}</p>}
      <dl className="item-facts">
        {(
          [
            ["To", d.chat],
            ["Topic", d.topic],
            ["State", d.state],
            ["Next", copy ? null : d.rec],
            ["Age", d.age],
            ["Notes", d.flags?.join(", ")],
          ] as const
        ).map(([k, val]) => (val ? [<dt key={k}>{k}</dt>, <dd key={k + "v"}>{val}</dd>] : null))}
      </dl>
    </>
  );
  return (
    <Frame name={d.number ? `Draft ${d.number}` : "Draft"} view={v} full={full}>
      {/* no summary: the words of a draft stand in full right above */}
      <p className="item-dim two-lines">
        {d.chat ? `To ${oneLine(d.chat)}. ` : ""}
        {p.gone ? "" : copy ? copyWords(d, whole.old ? d.number : t?.number) : oneLine(d.rec)}
      </p>
      {p.gone && (
        <p className="item-warn" role="status">
          This draft is no longer waiting.
        </p>
      )}
      {v.kept && !p.gone && (
        <div className="item-foot">
          {fill && (
            <button type="button" className="item-quiet" onClick={() => setLeft(!v.onFill(fill))}>
              Write "{fill}" in the box
            </button>
          )}
          <Address name={`draft ${d.id}`} label="Write about this draft" view={v} />
          {v.onSnoozeDraft && (
            <button type="button" className="item-quiet" disabled={snooze.busy} onClick={() => void putAway(v.onSnoozeDraft!)}>
              Snooze 1d
            </button>
          )}
          {left && <span className="item-warn">Your own words are in the box, so it was left alone.</span>}
        </div>
      )}
      {snooze.failed && (
        <p className="item-warn" role="status">
          {snooze.failed}
        </p>
      )}
      {!p.gone && t && !fill && !copy && <p className="item-dim">Can't be sent yet: {t.cardWhy ?? "it has no card"}.</p>}
      {fill && <p className="item-dim">Nothing here sends it. It goes out only when you type {fill} and press Enter.</p>}
    </Frame>
  );
}

export function ItemView(p: ItemViewProps): JSX.Element {
  const i = p.item;
  if (i.kind === "call") return <OpenCall call={i.call} view={p} />;
  if (i.kind === "closed") return <Closed call={i.call} view={p} />;
  if (i.kind === "answered") return <Answered row={i.row} view={p} />;
  return <Draft draft={i.draft} gone={i.gone} view={p} />;
}
