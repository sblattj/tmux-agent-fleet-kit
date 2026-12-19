// The DECIDE chat's list (#989): cards and patches are upserts by id, so a repeat is harmless. Same array back when
// nothing changed, so nothing is drawn again.
import type { DecideCard, DecideChatPage } from "../api/types";

export function mergePage(prev: DecideCard[], page: Pick<DecideChatPage, "reset" | "cards" | "patches">, before = false): DecideCard[] {
  const base = page.reset ? [] : prev;
  const byId = new Map(base.map((c) => [c.id, c]));
  const had = new Set(byId.keys());
  let changed = page.reset && prev.length > 0;
  // A patch for a card that is not loaded belongs to a page further back, which will bring the new state itself.
  const ids = new Set([...byId.keys(), ...page.cards.map((c) => c.id)]);
  for (const c of [...page.cards, ...page.patches.filter((x) => ids.has(x.id))]) {
    const old = byId.get(c.id);
    if (old && JSON.stringify(old) === JSON.stringify(c)) continue;
    byId.set(c.id, c);
    changed = true;
  }
  if (!changed) return prev;
  // Cards of one message share a time and the sort is stable, so they keep this order: a page from before goes first.
  const all = [...byId.values()];
  const list = before ? [...all.filter((c) => !had.has(c.id)), ...all.filter((c) => had.has(c.id))] : all;
  return list.sort((a, b) => (Date.parse(a.at) || 0) - (Date.parse(b.at) || 0));
}
