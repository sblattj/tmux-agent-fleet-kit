// One line for a failed write: a 409 busy reads "busy: <detail>", other hub errors give their detail.
import { ApiError } from "../api/types";

export function errorNote(e: unknown): string {
  if (e instanceof ApiError) {
    if (e.error === "busy") return e.detail ? `busy: ${e.detail}` : "busy: the pane is in use, try again";
    return e.detail ?? e.error;
  }
  return e instanceof Error ? e.message : String(e);
}
