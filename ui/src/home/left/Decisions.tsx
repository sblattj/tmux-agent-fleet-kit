// The side list (#1078): the calls that need an answer now, then the rest by area. A row's title opens the call in the
// middle, and its pick answers it with the version on screen, which the hub refuses when the call changed. Anything that
// makes one click unsafe (no pick, two different picks, out of date, acts outside the fleet) makes the pick open the call.
// So does a tap: without a mouse to rest on it, the pick's downside shows only on the open call.
// While the mouse is over the list no row moves by itself (useSteady).
import { useContext, useLayoutEffect, useRef, useState, type ComponentProps, type JSX, type ReactNode } from "react";
import { ApiError, STALE_VERSION, type AnswerEntry, type Call } from "../../api/types";
import { drawnLabel, LabelTag } from "../../calls/CallLabel";
import { useOnScreen } from "../../calls/onScreen";
import { errorNote } from "../../compose/errorNote";
import { answerOnce, answerState, useAnswers, type Post } from "../answers";
import { dueSoon, lookAt, oneClick, sections, type Pick } from "../callFacts";
import { isUnsure } from "../centre/sends";
import { callKey, callSummary } from "../item";
import { LiveAnswers } from "../ledger";
import { Panel } from "../Panel";
import { oneLine } from "../right/format";
import { byTouch, useNoHover } from "../useNoHover";
import { useSteady, type SteadyRow } from "../useSteady";
import "./left.css";

/** A mouse click this soon after the rows moved was aimed at what stood there before, so it sends nothing. */
export const MOVED_MS = 600;

export interface DecisionsProps {
  /** the open calls to list: the filter and the answers on their way are already taken out. null: still loading */
  calls: Call[] | null;
  /** why the list is empty */
  empty?: string;
  post: Post;
  /** the item kept open in the middle */
  held?: string | null;
  /** `byKey`: opened with the keyboard, so the focus goes along */
  onOpen(key: string, byKey: boolean): void;
  /** the list on screen is out of date: read the calls again now */
  onStale(): void;
  /** goes up with everything the human does to a call here */
  acted?: number;
  ticked?: ReadonlySet<string>;
  onTick?(ids: string[], on: boolean): void;
  /** opens the review of a batch; missing on a hub that takes none */
  onBatch?(title: string, ids: string[]): void;
  onSnooze?(ids: string[]): void;
  /** answers that did not go out, or may not have */
  trouble?: AnswerEntry[];
  onTrouble?(): void;
}

/** The list item of one open call. */
function WaitRow({ call, gone, ...rest }: { call: Call; gone: boolean } & ComponentProps<"li">): JSX.Element {
  return <li ref={useOnScreen<HTMLLIElement>(gone ? null : call.id, call.version)} className="wait-row" {...rest} />;
}

const DAY = 86_400_000;
/** "by 14:30", "by Fri 09:00", "by Jan 4" */
export function byTime(iso: string, now = new Date()): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
  // a week from now has today's weekday, so a day that far off gets its date
  if (d.getTime() - now.getTime() > 6 * DAY) return `by ${d.toLocaleDateString([], { month: "short", day: "numeric" })}`;
  return d.toDateString() === now.toDateString() ? `by ${time}` : `by ${d.toLocaleDateString([], { weekday: "short" })} ${time}`;
}

/** The small facts under a title. What takes a second look is in the warning colour. */
export function CallTags(p: { call: Call; list?: boolean }): JSX.Element | null {
  const { call: c } = p;
  const f = c.facts;
  const tags: ReactNode[] = [];
  const add = (key: string, text: string, warn = false, title?: string) =>
    tags.push(
      <span key={key} className={warn ? "tag tag-warn" : "tag"} title={title}>
        {text}
      </span>,
    );
  const left = c.dueAt ? Date.parse(c.dueAt) - Date.now() : NaN;
  if (left > 0 && (!p.list || dueSoon(c))) add("due", byTime(c.dueAt!), left < 2 * 3_600_000, "after this it is out of date");
  if (f?.lanes.length) add("lanes", f.lanes.length === 1 ? "1 lane waiting" : `${f.lanes.length} lanes waiting`, false, f.lanes.join(", "));
  if (f?.posts.length) add("posts", "can't be undone", true, `${f.posts.join(", ")}: acts outside the fleet`);
  if (c.stale) add("stale", "out of date", true, c.ageText);
  if (f?.unchecked.length) add("claims", "claims not checked", true);
  if (f?.joinedWith.length) add("joined", `answers ${f.joinedWith.join(", ")} too`);
  return tags.length ? <span className="tags">{tags}</span> : null;
}

export function Decisions(p: DecisionsProps): JSX.Element {
  const calls = p.calls ?? [];
  useAnswers();
  const noHover = useNoHover();
  const live = useContext(LiveAnswers);
  const [note, setNote] = useState<{ text: string; error: boolean } | null>(null);
  const [over, setOver] = useState(false);
  const list = useRef<HTMLUListElement>(null);
  const focused = useRef<{ id: string; index: number } | null>(null);
  const ticked = p.ticked ?? new Set<string>();

  const secs = sections(calls);
  const { rows, news } = useSteady(
    secs.flatMap((s) => s.calls.map((c) => ({ id: c.id, group: s.key, item: c }))),
    over,
    p.acted ?? 0,
  );
  const titles = useRef(new Map<string, string>());
  for (const s of secs) titles.current.set(s.key, s.title);
  const groups: { key: string; rows: SteadyRow<Call>[] }[] = [];
  for (const r of rows) {
    const g = groups[groups.length - 1];
    if (g?.key === r.group) g.rows.push(r);
    else groups.push({ key: r.group, rows: [r] });
  }

  // When a row already on screen moves or changes, remember when: see MOVED_MS. Rows added at the end move nothing.
  const drawn = rows.map((r) => `${r.id} ${r.item.version ?? ""}`);
  const before = useRef(drawn);
  const movedAt = useRef(-Infinity);
  useLayoutEffect(() => {
    const old = before.current;
    before.current = drawn;
    if (old.some((r, i) => drawn[i] !== r)) movedAt.current = performance.now();
    // The focused row is gone: go on from the title in its place. Never a pick, where a second Enter would answer.
    const f = focused.current;
    if (f && document.activeElement === document.body && !rows.some((r) => r.id === f.id)) {
      focused.current = null;
      list.current?.querySelectorAll<HTMLElement>(".wait-q")[Math.min(f.index, rows.length - 1)]?.focus();
    }
  }, [drawn.join("\n")]);

  const send = async (call: Call, rec: Pick) => {
    const typed = call.num + rec.letter;
    setNote({ text: `${call.id}: sending ${typed}...`, error: false });
    const r = await answerOnce(call, rec.letter, p.post);
    if (!r) return;
    if (r.kind === "sent") {
      // an answer that waits is said at the foot of the page, with Undo
      setNote(r.waits ? null : { text: `${call.id}: sent ${r.typed} (${rec.text}) to DECIDE.`, error: false });
    } else if (r.kind === "unsure") {
      setNote({
        text: isUnsure(r.error)
          ? `${call.id}: ${errorNote(r.error)}`
          : `${call.id}: the hub did not reply, so ${typed} may or may not have been sent. Check DECIDE.`,
        error: true,
      });
    } else {
      const code = r.error instanceof ApiError ? r.error.error : "";
      const why = typeof r.error === "string" ? r.error : errorNote(r.error);
      const text =
        code === STALE_VERSION
          ? `${call.id} changed or was answered since you saw it. Nothing was sent; read it again.`
          : code === "no_call"
            ? `${call.id} is no longer open. Nothing was sent.`
            : `${call.id} was not sent. ${why}`.trim();
      setNote({ text, error: true });
      if (code === STALE_VERSION || code === "no_call") p.onStale();
    }
  };

  const row = (r: SteadyRow<Call>, index: number) => {
    const c = r.item;
    const look = lookAt(c);
    const was = answerState(c);
    const sent = !r.gone && was.phase !== "free";
    const easy = r.gone || sent ? null : oneClick(c);
    const hit = noHover ? null : easy;
    const tag = drawnLabel(c.callLabel);
    const word = was.phase === "unsure" ? "maybe sent" : was.phase;
    const rec = look.rec;
    const why = look.alone && look.alone !== "needs a look" ? look.alone : "needs a look";
    const label = r.gone
      ? live.has(c.id) ? `${c.id} is answered` : `${c.id} is no longer open`
      : sent
        ? `Open ${c.id}, ${word} ${was.typed}`
        : hit
          ? `Answer ${c.id} with ${hit.letter}: ${hit.text} (recommended)`
          : look.asker && look.desk
            ? `Open ${c.id} to answer it. The asker picks ${look.asker.letter}, the desk picks ${look.desk.letter}`
            : !rec
              ? `Open ${c.id} to answer it, no recommendation`
              : easy
                ? `Open ${c.id} to answer it. Recommended ${rec.letter}: ${rec.text}`
                : `Open ${c.id} to answer it: it ${why}. Recommended ${rec.letter}: ${rec.text}`;
    const open = (byKey: boolean) => {
      if (!r.gone) p.onOpen(callKey(c.id), byKey);
    };
    const gone = live.has(c.id) ? "Answered" : "No longer open";
    return (
      <WaitRow
        key={c.id}
        call={c}
        gone={r.gone}
        data-waiting={r.gone ? undefined : c.id}
        data-item={r.gone ? undefined : callKey(c.id)}
        data-gone={r.gone || undefined}
        onFocus={() => (focused.current = { id: c.id, index })}
        onBlur={(e) => {
          if (!e.currentTarget.contains(e.relatedTarget)) focused.current = null;
        }}
      >
        {p.onTick && (
          <input
            type="checkbox"
            className="wait-tick"
            aria-label={`Tick ${c.id}`}
            checked={ticked.has(c.id) && !r.gone}
            disabled={r.gone}
            onChange={(e) => p.onTick!([c.id], e.target.checked)}
          />
        )}
        <div className="wait-main">
          <button
            type="button"
            className="wait-q"
            data-open=""
            tabIndex={0}
            aria-disabled={r.gone || undefined}
            aria-label={`Open ${c.id}${tag ? `, ${tag.label}` : ""}: ${oneLine(callSummary(c))}`}
            title={tag?.line ?? (c.ageText || undefined)}
            aria-current={p.held === callKey(c.id) ? "true" : undefined}
            onClick={(e) => open(e.detail === 0)}
          >
            <span className="two-lines">
              {tag && (
                <>
                  <LabelTag label={tag} short />{" "}
                </>
              )}
              {callSummary(c)}
            </span>
          </button>
          <div className="wait-foot">
            <button
              type="button"
              className={hit ? "wait-rec wait-rec-live" : "wait-rec"}
              tabIndex={0}
              aria-label={label}
              aria-disabled={r.gone || undefined}
              title={hit ? `Answers it with ${hit.letter}: ${hit.text}${hit.downside ? `. Downside: ${hit.downside}` : ""}` : r.gone ? undefined : `Opens the call${look.alone ? `: ${look.alone}` : ""}`}
              onClick={(e) => {
                if (r.gone) return;
                // The lock, not the last render, decides: two clicks can land before React draws the first.
                const now = answerState(c).phase;
                if (now === "sending" || (hit && now !== "free")) return;
                if (!hit || byTouch(e.nativeEvent)) return open(e.detail === 0);
                // detail is 0 for a key press, which follows the focused row and so can't hit the wrong one.
                if (e.detail > 0 && performance.now() - movedAt.current < MOVED_MS) {
                  setNote({ text: "The list just moved. Nothing was sent; click again.", error: false });
                  return;
                }
                void send(c, hit);
              }}
            >
              {r.gone ? (
                <span className="wait-rec-text">{gone}</span>
              ) : sent ? (
                <span className="wait-rec-text">{`${was.phase === "unsure" ? "sent?" : was.phase} ${was.typed}`}</span>
              ) : look.asker && look.desk ? (
                <>
                  <span className="wait-letter">{look.asker.letter}</span> asker <span className="wait-letter">{look.desk.letter}</span> desk
                </>
              ) : (
                <>
                  {rec && <span className="wait-letter">{rec.letter}</span>}
                  <span className="wait-rec-text">{rec ? rec.text : "no pick, open it"}</span>
                </>
              )}
            </button>
            <span className="wait-id">{c.id}</span>
          </div>
          {!r.gone && r.group === "now" && look.now && <div className="wait-why">{look.now}</div>}
          {!r.gone && <CallTags call={c} list />}
        </div>
      </WaitRow>
    );
  };

  let index = 0;
  const urgentNews = news.filter((n) => n.group === "now").length;
  return (
    <Panel label="Decisions" count={p.calls ? `${calls.length} open` : null} cmd="fleet decisions lr" className="left-decisions">
      {!p.calls && <p className="panel-note">Loading calls...</p>}
      {p.calls && rows.length === 0 && <p className="panel-note">{p.empty ?? "Nothing is waiting on you."}</p>}
      <div
        className="left-scroll"
        onPointerEnter={(e) => e.pointerType !== "touch" && setOver(true)}
        onPointerMove={(e) => e.pointerType !== "touch" && !over && setOver(true)}
        onPointerLeave={() => setOver(false)}
      >
        <ul className="left-list" ref={list}>
          {groups.flatMap((g) => {
            const here = g.rows.filter((r) => !r.gone);
            const easy = p.onBatch && g.key !== "now" ? here.filter((r) => !lookAt(r.item).alone) : [];
            const title = titles.current.get(g.key) ?? "";
            return [
              <li key={"head " + g.key} className={g.key === "now" ? "wait-area wait-area-now" : "wait-area"}>
                <h3>
                  {title} <span className="muted">{here.length}</span>
                </h3>
                {easy.length > 1 && (
                  <button type="button" className="btn-link" aria-label={`Take ${easy.length} recs in ${title}`} onClick={() => p.onBatch!(`Take the recs in ${title}`, here.map((r) => r.id))}>
                    Take {easy.length} recs
                  </button>
                )}
              </li>,
              ...g.rows.map((r) => row(r, index++)),
            ];
          })}
        </ul>
      </div>
      {/* under the list: over it, they would push the rows away from the mouse */}
      {!!p.trouble?.length && (
        <button type="button" className="wait-trouble" onClick={p.onTrouble}>
          {p.trouble.length === 1 ? `${p.trouble[0]!.items.map((i) => i.id).join(", ")}: the answer ${troubleWord(p.trouble[0]!)}` : `${p.trouble.length} answers need a look`}. Show
        </button>
      )}
      {ticked.size > 0 && (
        <div className="wait-bar" role="group" aria-label="Ticked calls">
          <b>{ticked.size} ticked</b>
          {p.onBatch && (
            <button type="button" className="btn btn-main" onClick={() => p.onBatch!(`Take the recs of ${ticked.size} ticked calls`, [...ticked])}>
              Take their recs
            </button>
          )}
          {p.onSnooze && (
            <button type="button" className="btn" onClick={() => p.onSnooze!([...ticked])}>
              Snooze
            </button>
          )}
          <button type="button" className="btn btn-quiet" onClick={() => p.onTick?.([...ticked], false)}>
            Clear
          </button>
        </div>
      )}
      {news.length > 0 && (
        <button type="button" className="wait-news" onClick={() => setOver(false)}>
          {news.length === 1 ? "1 new call" : `${news.length} new calls`}
          {urgentNews > 0 && `, ${urgentNews} need${urgentNews === 1 ? "s" : ""} you now`}. Show
        </button>
      )}
      {/* outside the list, so what happened to an answer never scrolls away */}
      <div className={note?.error ? "left-note left-note-error" : "left-note muted"} role="status">
        {note?.text}
      </div>
    </Panel>
  );
}

export const troubleWord = (e: AnswerEntry): string =>
  e.state === "not-sent" ? "was not sent" : e.state === "unsure" ? "may not have arrived" : "is not recorded yet";
