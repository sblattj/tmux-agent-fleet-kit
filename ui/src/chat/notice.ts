// What to show for a notice: a user record the CLI or the fleet wrote by itself. The server decides which records
// those are, from the transcript's own marks (lib/fleet_ui_transcript.py, is_notice); nothing here turns a typed
// message into a notice. Pure, so it is tested directly.

export type Notice =
  /** another lane's message: shown whole, under that lane's name */
  | { as: "lane"; from: string; text: string }
  /** short enough to stand on one line */
  | { as: "line"; text: string }
  /** one line that opens on click */
  | { as: "fold"; title: string; text: string };

/** Longer than this, or more than one line, and a notice folds. */
const ONE_LINE = 120;
const TITLE_MAX = 200;

const TAGS =
  "system-reminder|command-name|command-message|command-args|command-contents|local-command-stdout|" +
  "local-command-stderr|local-command-caveat|bash-input|bash-stdout|bash-stderr|user-prompt-submit-hook|" +
  "task-notification|cross-session-message|artifact-content-authored-by-others|tools-used-before-summary";
const WRAPPER = new RegExp(`</?(?:${TAGS})(?:\\s[^<>]*)?/?>`, "g");
/** Only inside a task notification: too plain to strip anywhere else. */
const TASK_FIELD = /<\/?(?:task-id|tool-use-id|output-file|status|summary|result|usage)>/g;
const COLOUR = /\u001b\[[0-9;]*m/g;

const LANE = /^\s*Another Claude session sent a message:\s*<cross-session-message\b([^>]*)>/;
const LANE_END = "</cross-session-message>";

function clean(raw: string): string {
  const task = /^\s*<task-notification>/.test(raw);
  const text = raw.replace(COLOUR, "").replace(WRAPPER, "");
  return (task ? text.replace(TASK_FIELD, "") : text).trim();
}

/** Null when nothing is left to show, such as a command that printed nothing. */
export function readNotice(raw: string): Notice | null {
  const lane = LANE.exec(raw);
  if (lane) {
    const body = raw.slice(lane[0].length);
    const end = body.lastIndexOf(LANE_END); // missing when the server cut a very long message
    const from = /\bfrom-name="([^"]*)"/.exec(lane[1]!)?.[1] || "another session";
    return { as: "lane", from, text: clean(end < 0 ? body : body.slice(0, end)) };
  }
  let text = clean(raw);
  if (/^\s*<command-(?:name|message)>/.test(raw)) {
    const name = /<command-name>([^<]*)<\/command-name>/.exec(raw)?.[1]?.trim();
    const args = /<command-args>([\s\S]*?)(?:<\/command-args>|$)/.exec(raw)?.[1]?.trim();
    if (name) text = args ? `${name} ${args}` : name;
  }
  if (!text) return null;
  if (text.length <= ONE_LINE && !text.includes("\n")) return { as: "line", text };
  const title = text.startsWith("This session is being continued from a previous conversation")
    ? "summary of the conversation so far"
    : text.split("\n", 1)[0]!.trim().slice(0, TITLE_MAX);
  return { as: "fold", title, text };
}

/** Claude Code marks pasted text inside a person's message with an opening and a closing tag that carry the same id.
 * Only that pair goes; any other tag in the message is the person's own text. */
export function typedText(text: string, truncated = false): string {
  const whole = text.replace(/<pasted_content id="([^"]*)">([\s\S]*?)<\/pasted_content id="\1">/g, "$2");
  return truncated ? whole.replace(/<pasted_content id="[^"]*">(?![\s\S]*<pasted_content)/, "") : whole;
}
