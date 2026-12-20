// Small text helpers for the right column. Everything here returns plain text; nothing is ever parsed as HTML.

/** 184k, 2.9M, 1.2B, and 999T+ for anything past that. Null or anything that is not a count is "unknown", never 0. */
export function tokens(n: number | null | undefined): string {
  if (typeof n !== "number" || !Number.isFinite(n) || n < 0) return "unknown";
  if (n < 1000) return String(Math.round(n));
  const units = ["k", "M", "B", "T"];
  let v = n / 1000;
  let u = 0;
  // 999,950 would round to 1000k: step up as soon as the rounded value reaches 1000
  while (Number(v.toPrecision(3)) >= 1000 && u < units.length - 1) {
    v /= 1000;
    u += 1;
  }
  if (Number(v.toPrecision(3)) >= 1000) return "999T+";
  return (v < 100 ? v.toFixed(1).replace(/\.0$/, "") : String(Math.round(v))) + units[u];
}

/** Control and bidirectional characters out, whitespace to single spaces: one line of untrusted text. */
export function oneLine(s: string | null | undefined): string {
  return (s ?? "")
    .replace(/[\u202a-\u202e\u2066-\u2069\u200e\u200f]/g, "")
    .replace(/[\u0000-\u001f\u007f-\u009f\s]+/g, " ")
    .trim();
}

/** "Dec 17" in local time, or "?" for a missing or bad time. */
export function shortDate(at: string | null | undefined): string {
  const t = at ? new Date(at) : null;
  if (!t || Number.isNaN(t.getTime())) return "?";
  return t.toLocaleDateString("en-US", { month: "short", day: "numeric" });
}

/** "12m", "3h", "2d" */
export function span(seconds: number): string {
  if (seconds < 3600) return `${Math.max(1, Math.floor(seconds / 60))}m`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
  return `${Math.floor(seconds / 86400)}d`;
}

/** The word before the colon of a draft's rec line ("hold: the cite moved" is "hold"). */
export function recWord(rec: string | null | undefined): string {
  return oneLine(rec).split(":")[0]!.split(" ")[0] ?? "";
}

// The labels `fleet outbox` gives a send card: 3, 3b, 3b2 (lib/fleet_outbox_numbers.py, TYPED).
const LABEL = /^[1-9][0-9]{0,8}(?:[b-z](?:[1-9][0-9]*)?)?$/;

/** "send 3" for a draft with a live card, else null. The number comes from the hub, so it is checked here: text with
 * a line break or a second command in it never reaches the composer. */
export function sendText(number: string | number | null | undefined): string | null {
  const n = typeof number === "number" ? String(number) : number;
  return typeof n === "string" && LABEL.test(n) && !/\s/.test(n) ? `send ${n}` : null;
}
