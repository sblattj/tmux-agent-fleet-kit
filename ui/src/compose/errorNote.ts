// One line for a failed write: a 409 busy reads "busy: <detail>", other hub errors give their detail.
import { ApiError, STALE_VERSION } from "../api/types";

export function errorNote(e: unknown): string {
  if (e instanceof ApiError) {
    if (e.error === "busy") return e.detail ? `busy: ${e.detail}` : "busy: the pane is in use, try again";
    if (e.error === STALE_VERSION) return e.detail ?? "this call changed, read it again";
    return e.detail ?? e.error;
  }
  return e instanceof Error ? e.message : String(e);
}

const sentence = (s: string): string => (/[.!?]$/.test(s) ? s : s + ".");

/** A failed send of typed text (#998), in plain words: not sent and why, or no clear answer, and where the text is. */
export function unsentNote(e: unknown): string {
  if (e instanceof ApiError && e.error === "unsure" && e.detail) return `${sentence(e.detail)} Your text is still here.`;
  // Any other named hub error means nothing was sent. A dropped connection or a bare HTTP error can come after the send.
  if (e instanceof ApiError && !e.error.startsWith("http_")) {
    const why = e.detail || (e.error === "busy" ? "Something else is using the lane's input box. Try again in a moment" : e.error);
    return `Not sent. ${sentence(why)} Your text is still here.`;
  }
  return `No clear answer from the fleet (${errorNote(e)}), so this may or may not have been sent. Check the lane before you send it again. Your text is still here.`;
}
