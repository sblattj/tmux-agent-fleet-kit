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
  /** what happens when it is picked; an older hub does not send it */
  impact?: string | null;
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
  /** #859: what the call is about; the calls of one topic can be snoozed together. An older hub does not send it. */
  topic?: string;
  /** #985: what the human may do with the call now ("snooze" shows the button); an older hub does not send it */
  allow?: string[];
  /** #989: send it back with the answer; the hub refuses (409 stale_version) if the call changed. Missing on an older hub. */
  version?: string | null;
  /** #1052: what the human already did with this call; null when it can't be made, absent from an older hub */
  callLabel?: CallLabel | null;
  /** #1078: what the side list says about the call, by the desk's own rules; an older hub does not send it */
  facts?: CallFacts;
  /** #1078: only on a call that came back from the table with words; an older hub does not send it */
  tabled?: TabledWords | null;
  /** #1073: askers that are parked and did not recheck this old call; an older hub does not send it */
  notRechecked?: string[];
  /** #1073: the last answer that was refused because the call was out of date; an older hub does not send it */
  refusedAnswer?: { answer: string; at: string } | null;
}

/** #1078: what people wrote while a call was tabled; a missing part is empty */
export interface TabledWords {
  reason: string;
  note: string;
  next: string;
  files: string[];
  notes: { at: string; by: string; text: string }[];
}

/** #1078: see "facts" in docs/ui/api-v1.md */
export interface CallFacts {
  /** why it needs an answer now; null when it can stay in its area */
  now: string | null;
  /** why it can't be answered in one click or in a batch; null when it can */
  alone: string | null;
  /** only `send NUMBER` in DECIDE answers it */
  send: boolean;
  /** letters that act outside the fleet or can't be undone */
  posts: string[];
  /** letters whose claims nobody checked */
  unchecked: string[];
  /** lanes that wait on it */
  lanes: string[];
  askerRec: string | null;
  /** DECIDE's pick, only where it differs from the asker's */
  deskRec: string | null;
  deskWhy: string | null;
  /** the calls one answer closes with it */
  joinedWith: string[];
}

export type AnswerWait = "waiting" | "undone" | "sending" | "typed" | "recorded" | "not-sent" | "unsure" | "settled";

/** #1078: one call in an answer that waits in the hub, or left it */
export interface AnswerItem {
  id: string;
  letter: string | null;
  text: string | null;
  says: string | null;
  summary: string | null;
  version: string | null;
  recorded: string | null;
}

export interface AnswerEntry {
  id: string;
  state: AnswerWait;
  /** what DECIDE gets, "342a 343b" */
  typed: string;
  /** seconds until it is typed; null once it is not waiting */
  leavesIn: number | null;
  at: number;
  stateAt: number | null;
  /** seconds since the state changed */
  ago: number;
  reason: string | null;
  unrecorded: boolean;
  items: AnswerItem[];
}

/** GET /api/v1/answers, newest first */
export interface AnswersState {
  wait: number;
  entries: AnswerEntry[];
}

/** POST /api/v1/answers */
export interface PutAnswers {
  /** one per click, so a repeat of the same click is one answer */
  key: string;
  items: { id: string; letter?: string; text?: string; version: string; sawStale: boolean }[];
}

export interface UndoResult {
  ok: boolean;
  /** false once it is being typed */
  undone: boolean;
  state: AnswerWait;
}

/** #1052: the hub's own words (lib/fleet_call_labels.py), drawn as they are */
export interface CallLabel {
  kind: "back" | "changed" | "seen" | "follow-up" | "unknown" | "new";
  label: string;
  /** for a list with one line per call */
  short: string;
  /** why, in one line; null for a new call */
  line: string | null;
}

/** #1052: a call that was on screen, and the version that was drawn */
export interface ShownCall {
  id: string;
  version: string;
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
  /** may this page type into DECIDE beside answering its calls? (`fleet ui decide-typing`). Missing on an older hub, which always could. */
  decideTyping?: boolean;
  calls: Call[];
  /** #985: how many calls are snoozed. This and the next two are missing on an older hub, and then their buttons hide. */
  snoozed?: number;
  /** #1069: those calls, soonest first; as many as `snoozed` says. Missing on an older hub, which can't list them. */
  snoozedCalls?: SnoozedCall[];
  /** #1069: the return times to offer as buttons, in the words the desk reads */
  snoozePresets?: string[];
  /** false when decisions-ui.json turns desktop notifications off */
  notify?: boolean;
  /** answered calls whose relay failed or is still queued, newest first */
  retries?: RetryRow[];
}

/** The desk-wide part of CallsState, for the row of buttons above the cards. */
export type CallTools = Pick<CallsState, "snoozed" | "snoozedCalls" | "snoozePresets" | "notify" | "retries">;

/** #1069: a call that is hidden until later */
export interface SnoozedCall {
  id: string;
  question: string;
  summary: string | null;
  from: string;
  topic: string;
  /** "event": it waits on something else than a time; "unknown": its return time can't be read */
  kind: "time" | "event" | "unknown";
  until: string | null;
  /** when it comes back, in words, in the hub's own time zone */
  back: string;
  /** which snooze this row shows: one that was moved since is not touched */
  token: string | null;
  canReturn: boolean;
  /** #1078: missing on an older hub */
  tabled?: TabledWords | null;
}

export interface RetryRow {
  id: string;
  question: string;
  verbatim: string;
  relayedTo: string[];
  badge: "failed" | "queued";
}

/** POST /decide/api/snooze (the older page's route) and POST /api/v1/outbox/<id>/snooze (#1054) */
export interface SnoozeResult {
  ok: boolean;
  id: string;
  snoozedUntil: string;
  /** #1069: the time said back in the hub's own time zone, the one that read "9am" */
  text?: string;
}

/** #1069: POST /decide/api/snooze for a topic. `ok` is false when not one of them was snoozed. */
export interface SnoozeTopicResult {
  ok: boolean;
  topic: string;
  snoozed: string[];
  skipped: { id: string; why: string }[];
  snoozedUntil: string;
  text: string;
}

/** #1069: POST /decide/api/unsnooze */
export interface UnsnoozeResult {
  ok: boolean;
  id: string;
  text: string;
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

/** One picture of POST /input, as base64. The hub tells its type from the bytes. */
export interface InputImage {
  data: string;
}

/** POST /input, /keys, /tell, /calls/<id>/answer */
export interface InputResult {
  ok: boolean;
  detail?: string;
  /** /answer only: what was typed into DECIDE's pane */
  typed?: string;
  /** #1078: it is in the hub and can still be undone; nothing was typed yet */
  waits?: boolean;
}

export type Key =
  | "Enter" | "Escape" | "Tab" | "BSpace" | "Up" | "Down" | "Left" | "Right" | "PageUp" | "PageDown" | "Home"
  | "End" | "C-c" | "C-d" | "C-l" | "C-u" | "C-r" | "Space"
  | { literal: string };

/** #989: `version` is the Call.version the human saw; without it the hub does not check. */
export type AnswerBody = ({ letter: string } | { text: string }) & { version?: string };

export function withVersion(body: AnswerBody, version: string | null | undefined): AnswerBody {
  return version ? { ...body, version } : body;
}

/** The ApiError.error of an answer to a call that changed or was answered since it was drawn. Nothing was typed. */
export const STALE_VERSION = "stale_version";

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

/** One tab in the bar: HOME (the main screen, which hides the bar), CMD, then MTR and LRN while the fleet runs their desks, then one per worker lane. */
export interface TabSpec {
  id: string;
  kind: "home" | "cmd" | "mtr" | "lrn" | "lane";
  label: string;
  lane?: string;
}

// ---------------------------------------------------------------- the three-column main screen (#989)

/** What every panel route says about its data. `at` is when it was read; a list is null until the first read is done. */
export interface PanelState {
  rev: string;
  at: string | null;
  ageSec: number | null;
  /** no data yet, the first read is running */
  loading: boolean;
  /** the last refresh failed or is overdue; the data is the older read */
  stale: boolean;
  error: string | null;
}

/** Token counts, never money. */
export interface BurnWindow {
  in: number;
  cacheWrite: number;
  cacheRead: number;
  out: number;
  total: number;
}

/** GET /api/v1/burn. A null window is unknown, not zero. */
export interface BurnState extends PanelState {
  h1: BurnWindow | null;
  h24: BurnWindow | null;
  d3: BurnWindow | null;
  d7: BurnWindow | null;
}

export interface DraftRow {
  id: string;
  /** what to type after "send", "3" or "3b"; null when no card for it is live, and then it can't be sent by number */
  number: string | null;
  topic: string | null;
  line: string;
  /** "ready: ..." or "hold: ..." */
  rec: string | null;
  state: string;
  chat?: string | null;
  /** "teams", "messages", "email"...; null when the draft does not name one */
  app?: string | null;
  age?: string | null;
  flags?: string[];
}

/** GET /api/v1/outbox */
export interface OutboxState extends PanelState {
  drafts: DraftRow[] | null;
  /** #1054: how many more are snoozed. Missing on an older hub, which can't snooze one, so its button hides. */
  snoozed?: number;
}

export interface DecisionRow {
  id: string;
  at: string;
  date: string;
  pick: string | null;
  kind: string;
  question: string;
  answer: string;
  asker: string | null;
  /** #996: as on a call; both absent from an older hub */
  summary?: string | null;
  /** #996: the options as they were when the call was answered */
  options?: CallOption[];
}

/** GET /api/v1/outbox/<id>/text (#997): one draft in full. When `withheld` is set, all else but `id` is null. */
export interface DraftText {
  id: string;
  state: string | null;
  text: string | null;
  maskedCount: number | null;
  /** the live card's number, only when that card shows exactly this text */
  number: string | null;
  /** "copy": the person sends it by hand, "send N" is refused */
  way: "send" | "copy" | null;
  cardWhy: string | null;
  withheld: { code: string; why: string } | null;
}

/** GET /api/v1/decisions/recent?limit=N */
export interface DecisionsState extends PanelState {
  decisions: DecisionRow[] | null;
}

export interface RelayRow {
  id: string | null;
  at: string;
  dir: "in" | "out";
  peer: string;
  relay?: string | null;
  from_lane?: string | null;
  to_lane?: string | null;
  status?: string | null;
  line: string;
  /** what the delivery said, such as why it was refused; an older hub does not say */
  detail?: string | null;
}

export interface DeskViewRow {
  name: string;
  state: "live" | "parked" | "stopped" | "stuck" | "off" | "unknown";
  /** null unless `state` is "live" */
  activity: "working" | "idle" | "waiting" | "starting" | "unknown" | null;
  /** null when it can't be told; a desk that is off or parked on purpose is healthy */
  healthy: boolean | null;
  reason: string | null;
  task: string;
  unread: number;
}

/** GET /api/v1/desks */
export interface DesksState extends PanelState {
  desks: DeskViewRow[] | null;
}

/** GET /api/v1/relay/messages?limit=N */
export interface RelayState extends PanelState {
  messages: RelayRow[] | null;
}

interface CardBase {
  id: string;
  at: string;
}

export interface TextCard extends CardBase {
  type: "text";
  role: MessageRole;
  text: string;
  truncated?: boolean;
}

export interface TableCard extends CardBase {
  type: "table";
  columns: string[];
  align: ("left" | "right" | "center" | null)[];
  rows: string[][];
  truncated?: boolean;
}

export interface ChartCard extends CardBase {
  type: "chart";
  kind: "bar";
  title: string | null;
  unit: string | null;
  bars: { label: string; value: number }[];
  truncated?: boolean;
}

/** A call in the chat: the /calls card, what happened to it, and what each button types. */
export interface CallCard extends Omit<Call, "options"> {
  type: "call";
  /** the call's id, "Q12" (`id` is the card's own) */
  call: string;
  status: string;
  /** still open and answerable */
  live: boolean;
  answer: string | null;
  answeredAt: string | null;
  options: (CallOption & { pick?: string; typed?: string })[];
}

export type DecideCard = TextCard | TableCard | ChartCard | CallCard;

/** GET /api/v1/decide/chat?after=CURSOR | ?before=CURSOR, &limit=N */
export interface DecideChatPage {
  rev: string;
  decide: string | null;
  sessionId: string | null;
  source: string | null;
  /** pass as ?after=; null on a ?before= page (keep the one you have) */
  cursor: string | null;
  /** pass as ?before= for the page before this one; null when there is none */
  older: string | null;
  /** the cursor no longer fits (a new session): replace the list */
  reset: boolean;
  working: boolean | null;
  asOf: string | null;
  cards: DecideCard[];
  /** older call cards whose state changed: upsert by id */
  patches: DecideCard[];
}

/** What Home.tsx gives each panel on the right. */
export interface PanelProps<T> {
  /** null until the first read came back */
  data: T | null;
  /** the last read failed; `data` may still hold the one before */
  error: string | null;
  /** the hub is older and has no such route: say so in one muted line */
  unsupported: boolean;
  /** seconds since the data was read, counted on this side; null when unknown */
  ageS: number | null;
}
