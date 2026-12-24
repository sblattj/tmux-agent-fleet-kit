// What the side list needs to know about a call (#1078). The rules are the hub's (`facts`); an older hub sends none, and
// then only what the page always checked is left: a rec, a version, not out of date, open to a pick.
import type { Call } from "../api/types";
import { callSummary, optionText } from "./item";
import { oneLine } from "./right/format";

export const NO_AREA = "Other";

export const areaOf = (c: { topic?: string | null }): string => oneLine(c.topic) || NO_AREA;
/** "garden-shop" as a heading: "Garden shop". */
export function areaName(area: string): string {
  const words = area.replace(/[-_]+/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export interface Pick {
  letter: string;
  text: string;
  downside?: string;
}
export interface Look {
  /** why it needs an answer now, in the hub's words */
  now: string | null;
  /** why one click or a batch can't answer it */
  alone: string | null;
  /** the pick the asker and the desk agree on */
  rec: Pick | null;
  /** set when they differ */
  asker: Pick | null;
  desk: Pick | null;
}

const pickOf = (c: Call, letter: string | null | undefined): Pick | null => {
  const o = letter ? c.options.find((x) => x.letter === letter) : undefined;
  return o ? { letter: o.letter, text: optionText(o), ...(o.downside ? { downside: o.downside } : {}) } : null;
};

export function lookAt(c: Call): Look {
  const f = c.facts;
  const marked = c.options.find((o) => o.rec)?.letter;
  const differ = !!f?.deskRec && f.deskRec !== f.askerRec;
  const rec = differ ? null : pickOf(c, f ? (f.askerRec ?? marked) : marked);
  const shut = !c.version || (c.allow && !c.allow.includes("pick")) ? "needs a look" : null;
  return {
    now: f?.now ?? null,
    alone: f?.alone ?? shut ?? (c.stale ? "is out of date" : rec ? null : "has no recommendation"),
    rec,
    asker: differ ? pickOf(c, f?.askerRec) : null,
    desk: differ ? pickOf(c, f?.deskRec) : null,
  };
}

/** One click on the row answers it. A call that needs an answer now may still have a plain pick: it is on its own already. */
export function oneClick(c: Call): Pick | null {
  const l = lookAt(c);
  if (!l.rec || !c.version || c.stale || (c.allow && !c.allow.includes("pick"))) return null;
  if (!l.alone) return l.rec;
  return l.now && c.facts && !c.facts.send && !c.facts.posts.length && !c.facts.unchecked.length && !c.subject ? l.rec : null;
}

/** This option acts outside the fleet, or can't be undone. */
export const cantUndo = (c: Call, letter: string): boolean => !!c.facts?.posts.includes(letter);

/** Every call goes out of date some day; less than a day away is worth a word. */
export const dueSoon = (c: Call, now = Date.now()): boolean => {
  const left = c.dueAt ? Date.parse(c.dueAt) - now : NaN;
  return left > 0 && left < 86_400_000;
};

export type Kind = "" | "look" | "due" | "waits";
export interface Filter {
  q: string;
  area: string;
  kind: Kind;
}
export const NO_FILTER: Filter = { q: "", area: "", kind: "" };
export const filtering = (f: Filter): boolean => !!(f.q.trim() || f.area || f.kind);

const hasWords = (q: string, parts: (string | null | undefined)[]) => {
  const all = parts.filter(Boolean).join(" ").toLowerCase();
  return q.toLowerCase().split(/\s+/).every((w) => all.includes(w));
};

export function matches(c: Call, f: Filter): boolean {
  if (f.area && areaOf(c) !== f.area) return false;
  if (f.kind === "look" && !lookAt(c).alone) return false;
  if (f.kind === "due" && !lookAt(c).now && !c.stale && !dueSoon(c)) return false;
  if (f.kind === "waits" && !c.facts?.lanes.length) return false;
  return hasWords(f.q, [c.id, areaOf(c), areaName(areaOf(c)), c.from, c.summary, c.question, ...c.options.map((o) => o.text)]);
}
export const matchesSnoozed = (c: { id: string; topic: string; from: string; summary: string | null; question: string }, f: Filter): boolean =>
  (!f.area || areaOf(c) === f.area) && hasWords(f.q, [c.id, areaName(areaOf(c)), c.topic, c.from, c.summary, c.question]);

export interface Section {
  /** "now" or the area */
  key: string;
  title: string;
  calls: Call[];
}

/** The side list: what needs an answer now, then the rest by area. Areas stand in the order of the alphabet, so a call
 *  that comes or goes never moves another area to a new place. */
export function sections(calls: Call[]): Section[] {
  const now: Call[] = [];
  const by = new Map<string, Call[]>();
  for (const c of calls) {
    if (lookAt(c).now) now.push(c);
    else by.set(areaOf(c), [...(by.get(areaOf(c)) ?? []), c]);
  }
  const areas = [...by].sort(([a], [b]) => Number(a === NO_AREA) - Number(b === NO_AREA) || a.localeCompare(b));
  return [
    ...(now.length ? [{ key: "now", title: "Needs you now", calls: now }] : []),
    ...areas.map(([area, list]) => ({ key: "area:" + area, title: areaName(area), calls: list })),
  ];
}

export interface BatchSplit {
  go: { call: Call; pick: Pick }[];
  out: { id: string; title: string; why: string; open: boolean }[];
}

/** What a batch answers and what it leaves out, with the reason. `seen`: the versions that were on screen when the review
 *  opened, so a call that changed since then is left out. */
export function splitBatch(ids: string[], calls: Call[], seen?: ReadonlyMap<string, { version: string | null; title: string }>): BatchSplit {
  const by = new Map(calls.map((c) => [c.id, c]));
  const go: BatchSplit["go"] = [];
  const out: BatchSplit["out"] = [];
  const joined = new Map<string, string>();
  for (const id of ids) {
    const c = by.get(id);
    const was = seen?.get(id);
    if (!c) {
      out.push({ id, title: was?.title ?? id, why: "is no longer open", open: false });
      continue;
    }
    const { alone, rec } = lookAt(c);
    const why =
      was && was.version !== (c.version ?? null)
        ? "changed while this was open"
        : (alone ?? (!rec ? "has no recommendation" : joined.has(id) ? `is answered together with ${joined.get(id)}` : null));
    if (why || !rec) {
      out.push({ id, title: callSummary(c), why: why ?? "", open: true });
      continue;
    }
    go.push({ call: c, pick: rec });
    for (const j of c.facts?.joinedWith ?? []) joined.set(j, id);
  }
  return { go, out };
}
