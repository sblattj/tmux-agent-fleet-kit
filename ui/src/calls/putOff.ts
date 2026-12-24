// Snoozes one call, or a topic's calls that are on the page, until the human's own words (#1069). Owner: fe-compose.
import type { Api } from "../api/client";
import type { PutOff, PutOffResult } from "./SnoozeUntil";

export async function putOff(api: Api, what: PutOff, when: string): Promise<PutOffResult & { ids: string[] }> {
  if ("topic" in what) {
    const r = await api.snoozeTopic(what.topic, what.ids, when);
    return { ok: r.ok, text: r.text, ids: r.snoozed };
  }
  const r = await api.snooze(what.id, when);
  return { ok: true, text: r.text ?? `${r.id} snoozed until ${new Date(r.snoozedUntil).toLocaleString()}`, ids: [r.id] };
}
