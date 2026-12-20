// The TypeScript mirror of every shape in docs/ui/api-v1.md. The fixtures in test/fixtures/ui/api/*.json are
// examples of these types; a contract change edits both, through the lead.

/** GET /api/v1/health */
export interface Health {
  ok: boolean;
  api: number;
  hub: string;
  kit: string;
  features: string[];
}

export type DeskSlot = "auth" | "route" | "decide" | "watch" | "browse" | "learn";
export type LaneStatus = "live" | "parked" | "gone";
export type LaneActivity = "working" | "waiting" | "idle" | "unknown";
export type LaneView = "chat" | "terminal";

export interface Lane {
  name: string;
  role: string;
  cli: string;
  status: LaneStatus;
  activity: LaneActivity;
  unread: number;
  pane: string | null;
  view: LaneView;
  sessionId: string | null;
  /** #992: stays through a park and reopen, and differs for a new lane under an old name; an older hub does not send it */
  laneId?: string | null;
  /** home directory shown as ~ */
  dir: string | null;
  at: string;
  /** newest timestamp in the lane's transcript */
  lastAt: string | null;
}

/** GET /api/v1/lanes */
export interface LanesState {
  rev: string;
  /** desk slot -> roster name filling it, or null */
  desks: Record<DeskSlot, string | null>;
  /** slots of the desks this fleet no longer has; an older hub does not send it */
  retired?: (DeskSlot | "listen")[];
  lanes: Lane[];
}

export interface Diff {
  path: string;
  /** null for Write (a new file) */
  old: string | null;
  new: string;
}

export type ToolStatus = "ok" | "error" | "running";

export interface Tool {
  name: string;
  /** one line: file path, command, pattern or description */
  summary: string;
  input: Record<string, unknown>;
  status: ToolStatus;
  result?: string | null;
  truncated?: boolean;
  diffs: Diff[];
}

export type MessageRole = "user" | "assistant";
export type MessageKind = "text" | "thinking" | "tool" | "notice";

export interface Message {
  id: string;
  at: string;
  role: MessageRole;
  kind: MessageKind;
  /** text, thinking and notice messages */
  text?: string;
  /** tool messages */
  tool?: Tool;
  truncated?: boolean;
}

/** A tool_result whose tool_use was in an earlier page. */
export interface Patch {
  id: string;
  status: ToolStatus;
  result: string | null;
  truncated?: boolean;
}

/** GET /api/v1/lanes/<name>/transcript */
export interface TranscriptPage {
  lane: string;
  sessionId: string | null;
  source: string | null;
  /** "<sessionId>:<byte offset>" */
  cursor: string | null;
  reset: boolean;
  messages: Message[];
  patches: Patch[];
}

/** GET /api/v1/lanes/<name>/screen */
export interface Screen {
  lane: string;
  pane: string;
  rev: string;
  cols: number;
  rows: number;
  cursor: { x: number; y: number };
  /** ANSI text from tmux capture-pane -e */
  text: string;
  at: string;
}

export interface CallOption {
  letter: string;
  text: string;
  rec: boolean;
  downside: string | null;
}

export interface Call {
  id: string;
  num: string;
  from: string;
  at: string;
  question: string;
  /** #996: the asker's one plain sentence, up to 90 characters; null when the call has none, absent from an older hub */
  summary?: string | null;
  options: CallOption[];
  /** Q385: where the call came from ("from probe", "from listen"); null for old rows and lane-opened calls */
  sourceTag?: string | null;
  /** #140: when it opened and was last refreshed, and the one-line age ("asked 3h ago, not refreshed", "STALE: ...") */
  openedAt?: string;
  refreshedAt?: string | null;
  ageText?: string;
  /** #140: past its TTL (2h when a pick posts outside the fleet, else 24h, unless the asker set one) */
  stale?: boolean;
  ttl?: string;
  dueAt?: string | null;
  /** #140: the pinned PR, "acme/widget#12 @ abc1234 (open)"; an irreversible pick re-checks it */
  subject?: string | null;
  /** #552: the PR action policy row that prefilled the rec; null when no row fit or the call has no PR facts */
  policy?: CallPolicy | null;
  /** #985: what the human may do with the call now ("snooze" shows the button); an older hub does not send it */
  allow?: string[];
}

/** #552: a pr-policy.json row matched at open. It only moved the rec; nothing posts until the human picks. */
export interface CallPolicy {
  row: string;
  action: string;
  /** the option the rec moved to; null when no option offers the row's action */
  letter: string | null;
  rule: string;
  askerRec: string | null;
  note?: string;
  body?: string;
}

/** GET /api/v1/calls */
export interface CallsState {
  rev: string;
  decide: string | null;
  calls: Call[];
  /** #985: how many calls are snoozed. This and the next two are missing on an older hub, and then their buttons hide. */
  snoozed?: number;
  /** false when decisions-ui.json turns desktop notifications off */
  notify?: boolean;
  /** answered calls whose relay failed or is still queued, newest first */
  retries?: RetryRow[];
}

/** The desk-wide part of CallsState, for the row of buttons above the cards. */
export type CallTools = Pick<CallsState, "snoozed" | "notify" | "retries">;

export interface RetryRow {
  id: string;
  question: string;
  verbatim: string;
  relayedTo: string[];
  badge: "failed" | "queued";
}

/** POST /decide/api/snooze (the older page's route) */
export interface SnoozeResult {
  ok: boolean;
  id: string;
  snoozedUntil: string;
}

/** POST /decide/api/retry */
export interface RetryResult {
  ok: boolean;
  id: string;
  delivery: Record<string, string>;
  status: string;
}

/** An answer Refresh all found elsewhere: keep the call open (A) or use it (B, then confirm). */
export interface RefreshRow {
  id: string;
  from: string;
  question: string;
  b: { kind: string; quote: string; text: string; at?: string | null; source: string };
  choice: "A" | "B" | null;
  state: string;
}

/** GET and POST /decide/api/refresh. Before the first refresh the hub sends only empty rows. */
export interface RefreshState {
  at?: string;
  rows: RefreshRow[];
  ungrounded?: number;
  errors?: string[];
}

export interface Banner {
  id: string;
  /** the number to match, drawn big */
  match: string;
  for: string;
  what: string;
  at: string;
}

export interface SignIn {
  id: string;
  for: string;
  what: string;
  at: string;
}

/** GET /api/v1/auth */
export interface AuthState {
  rev: string;
  banner: Banner | null;
  openAsks: number;
  signin: SignIn | null;
}

/** One desk's automation switch (fleet_auto.state): issue #142 */
export interface AutoDesk {
  desk: "watch" | "learn";
  on: boolean;
  since: string | null;
  until: string | null;
  by: string | null;
  why: string | null;
  /** "auto: on", or "auto: off (since 14:02, back on at 16:02)" */
  text: string;
}

/** GET /api/v1/auto, and the body of POST /api/v1/auto (without rev) */
export interface AutoState {
  rev?: string;
  desks: AutoDesk[];
}

/** POST /api/v1/auto body: `for` only with on=false */
export interface AutoBody {
  desk: "watch" | "learn" | "all";
  on: boolean;
  for?: string;
}

/** POST /input, /keys, /tell, /calls/<id>/answer */
export interface InputResult {
  ok: boolean;
  detail?: string;
  /** /answer only: what was typed into DECIDE's pane */
  typed?: string;
}

export type Key =
  | "Enter" | "Escape" | "Tab" | "BSpace" | "Up" | "Down" | "Left" | "Right" | "PageUp" | "PageDown" | "Home"
  | "End" | "C-c" | "C-d" | "C-l" | "C-u" | "C-r" | "Space"
  | { literal: string };

export type AnswerBody = { letter: string } | { text: string };

/** Every 4xx/5xx body: {"error": "<code>", "detail": "<human sentence>"} */
export interface ApiErrorBody {
  error: string;
  detail?: string;
}

export class ApiError extends Error {
  readonly status: number;
  readonly error: string;
  readonly detail: string | undefined;

  constructor(status: number, error: string, detail?: string) {
    super(detail ? `${error}: ${detail}` : error);
    this.name = "ApiError";
    this.status = status;
    this.error = error;
    this.detail = detail;
  }
}

/** One tab in the bar: CMD, then MTR and LRN while the fleet runs their desks, then one per worker lane. */
export interface TabSpec {
  id: string;
  kind: "cmd" | "mtr" | "lrn" | "lane";
  label: string;
  lane?: string;
}
