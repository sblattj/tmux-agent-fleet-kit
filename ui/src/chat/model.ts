// Pure chat logic: merging transcript pages (reset, append, patches), grouping the timeline into work groups, and
// the line diff for Edit/MultiEdit/Write. No React here, so it is tested directly.
import type { Diff, Message, Patch, TranscriptPage } from "../api/types";

export interface Timeline {
  messages: Message[];
  /** Patches whose tool is not in the list yet, applied when it arrives. */
  pending: Map<string, Patch>;
}

export function emptyTimeline(): Timeline {
  return { messages: [], pending: new Map() };
}

function patchTool(m: Message, p: Patch): Message {
  if (!m.tool) return m;
  const tool = { ...m.tool, status: p.status, result: p.result };
  if (p.truncated !== undefined) tool.truncated = p.truncated;
  return { ...m, tool };
}

/**
 * Merge one page into the timeline. `fresh` (first page, or `reset`) replaces the list; otherwise new messages are
 * appended (a message whose id is already present replaces it in place). Patches update earlier tool rows.
 */
export function applyPage(prev: Timeline, page: TranscriptPage, fresh: boolean): Timeline {
  // An idle poll (nothing new) keeps the same object, so React skips the re-render.
  if (!fresh && !page.messages.length && !page.patches.length) return prev;
  const pending = fresh ? new Map<string, Patch>() : new Map(prev.pending);
  let list: Message[];
  if (fresh) {
    list = page.messages.slice();
  } else {
    list = prev.messages.slice();
    const at = new Map(list.map((m, i) => [m.id, i]));
    for (const m of page.messages) {
      const i = at.get(m.id);
      if (i === undefined) {
        at.set(m.id, list.length);
        list.push(m);
      } else list[i] = m;
    }
  }
  for (const p of page.patches) pending.set(p.id, p);
  if (pending.size) {
    list = list.map((m) => {
      const p = pending.get(m.id);
      if (!p || !m.tool) return m;
      pending.delete(m.id);
      return patchTool(m, p);
    });
  }
  return { messages: list, pending };
}

export type Item =
  | { type: "message"; key: string; message: Message }
  | { type: "work"; key: string; messages: Message[] };

/** Consecutive tool and thinking messages collapse into one work group; everything else stands alone. */
export function groupTimeline(messages: Message[]): Item[] {
  const out: Item[] = [];
  let work: Message[] | null = null;
  for (const m of messages) {
    if (m.kind === "tool" || m.kind === "thinking") {
      if (!work) {
        work = [];
        out.push({ type: "work", key: "w:" + m.id, messages: work });
      }
      work.push(m);
    } else {
      work = null;
      out.push({ type: "message", key: m.id, message: m });
    }
  }
  return out;
}

export type DiffLine = { op: " " | "+" | "-"; text: string };

function splitLines(s: string | null): string[] {
  if (!s) return [];
  const lines = s.split("\n");
  if (lines[lines.length - 1] === "") lines.pop();
  return lines;
}

/** Above this many LCS cells the diff falls back to "all removed, then all added". */
const MAX_CELLS = 4_000_000;

/** A unified line diff (LCS) of old -> new. `old: null` (a Write) gives every line as added. */
export function lineDiff(oldText: string | null, newText: string): DiffLine[] {
  const a = splitLines(oldText);
  const b = splitLines(newText);
  // Trim the common head and tail first; most edits are small.
  let head = 0;
  while (head < a.length && head < b.length && a[head] === b[head]) head++;
  let tail = 0;
  while (tail < a.length - head && tail < b.length - head && a[a.length - 1 - tail] === b[b.length - 1 - tail]) tail++;
  const out: DiffLine[] = a.slice(0, head).map((text) => ({ op: " ", text }));
  const am = a.slice(head, a.length - tail);
  const bm = b.slice(head, b.length - tail);
  const n = am.length;
  const m = bm.length;
  if (n * m > MAX_CELLS) {
    for (const text of am) out.push({ op: "-", text });
    for (const text of bm) out.push({ op: "+", text });
  } else {
    // lcs[i][j] = LCS length of am[i..] and bm[j..], in one flat array.
    const w = m + 1;
    const lcs = new Uint32Array((n + 1) * w);
    for (let i = n - 1; i >= 0; i--) {
      for (let j = m - 1; j >= 0; j--) {
        lcs[i * w + j] = am[i] === bm[j] ? lcs[(i + 1) * w + j + 1] + 1 : Math.max(lcs[(i + 1) * w + j], lcs[i * w + j + 1]);
      }
    }
    let i = 0;
    let j = 0;
    while (i < n && j < m) {
      if (am[i] === bm[j]) {
        out.push({ op: " ", text: am[i] });
        i++;
        j++;
      } else if (lcs[(i + 1) * w + j] >= lcs[i * w + j + 1]) out.push({ op: "-", text: am[i++] });
      else out.push({ op: "+", text: bm[j++] });
    }
    while (i < n) out.push({ op: "-", text: am[i++] });
    while (j < m) out.push({ op: "+", text: bm[j++] });
  }
  for (const text of a.slice(a.length - tail)) out.push({ op: " ", text });
  return out;
}

export interface DiffCounts {
  added: number;
  removed: number;
}

export function countDiff(lines: DiffLine[]): DiffCounts {
  let added = 0;
  let removed = 0;
  for (const l of lines) {
    if (l.op === "+") added++;
    else if (l.op === "-") removed++;
  }
  return { added, removed };
}

export function countDiffs(diffs: Diff[]): DiffCounts {
  const total = { added: 0, removed: 0 };
  for (const d of diffs) {
    const c = countDiff(lineDiff(d.old, d.new));
    total.added += c.added;
    total.removed += c.removed;
  }
  return total;
}

/** The first line of a text, cut to `max` characters, for one-line previews. */
export function preview(text: string | undefined | null, max = 120): string {
  const first = (text ?? "").trim().split("\n")[0] ?? "";
  return first.length > max ? first.slice(0, max - 3) + "..." : first;
}
