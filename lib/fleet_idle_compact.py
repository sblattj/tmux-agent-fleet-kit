#!/usr/bin/env python3
"""Issue #1062: compact a desk or lane once after it sat idle, so its next turn does not re-send a large context.

  fleet idle-compact --dry-run [--json]   every live session: would be compacted, or why not. Writes and types nothing.
  fleet idle-compact tick                 the schedule's idle-compact job, every 2 minutes. At most one session a run.

Off by default: only a role that roles.toml [idle_compact] names is ever looked at, and without one the schedule does
not even start the job. The compact is the one a park does: the mesh's guarded typer (OpenCode: a request to its own
server, nothing typed), then the CLI's own record of a finished or failed compact.

Every rule of why_not() has to hold, and holds again under the pane's lock right before the text goes in and before its
Enter. "Work" is the last thing that came in (a prompt) or the last tool call, except calls that only report. The
session's state counts as saved when its goal file or handoff was written after that. Other processes write the DECIDE
desk's goal file too, so its time proves nothing there: DECIDE has to have run a desk command that writes (WRITES) after
the last thing that came in, and that command has to have said OK. A handoff that `fleet handoff` made proves nothing:
it is an excerpt of the transcript, which any command can write while the session sleeps.

One try per idle spell, whatever comes of it: $FLEET_STATE/idle-compact/NAME.json is written before anything is typed and
holds until new work shows up. It also keeps when our compacts ran, so the compaction-loop check (#975) leaves them out,
and the session's last activity before ours, so a compact does not make an idle session look active to fleet tick.

Three more things live only in the conversation and fade in a summary, so each is a reason to skip: an item of the last
inbox read that the session never named afterwards, a standing instruction a person typed since the last compact, and a
last text that ends in a question. All three are matched on words, so they catch the usual cases, not every one.

A compact pays only while the prompt cache still holds the context (an hour at best): later it costs more than it saves.
"""
import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_compact_loop as cl  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_pause as pause  # noqa: E402
import fleet_roles as roles  # noqa: E402

LIFECYCLE = os.path.join(os.path.dirname(HERE), "bin", "fleet-lifecycle")
CLIS = ("claude", "codex", "opencode", "kiro", "agy")
KIRO_WINDOW = 200000   # Kiro writes only a percentage. Its models have at least this window, so this never reads high
HUMAN_QUIET = 60       # seconds without a key from someone looking at the pane
WAIT = 600             # as park's COMPACT_WAIT
CACHE = 3600           # seconds a prompt cache lives at best
TRIES = 30             # runs, an hour of them, that try to send a cut prompt again
SETTLE = 20            # seconds for the session to be back at its prompt after the compact
# calls that only tell someone, or look: what they carry is on disk or in the other session already
OUTGOING = re.compile(r"(?:^|__|[_.])(?:SendMessage|peer_send|peer_list|ToolSearch)$")
QUIET = re.compile(r"^\s*(?:fleet-goal\s+(?:check|wait|would-wait|condition|close)\b|echo\b|true\b|cd\b|$)")
DESK = re.compile(r"^\s*(?:(?:bash\s+)?\S*desk\.sh|\S*fleet\s+decisions(?:\s+desk)?)\s+(.*)$")
WRITES = re.compile(r"^(?:queue\s+input|take|add|answer|elsewhere|amend|revise|overtaken|join|pick)\b")
DESK_WRITE_TOOL = re.compile(r"(?:^|__|[_.])decision_(?:answer|open|revise)$")
DESK_READ_TOOL = re.compile(r"(?:^|__|[_.])decision_(?:list|find)$")
OWN_TEXT = re.compile(r"^\s*(?:<local-command-|/compact\b|Caveat: The messages below)")
OWN_COMMAND = re.compile(r"<command-name>\s*/?(?:compact|goal)\s*</command-name>")
WROTE = re.compile(r"^[ \t]*(?:OK|GATE)\b", re.M)  # what a desk command that wrote prints
FAILED = re.compile(r"^[ \t]*(?:FAIL|ERROR|Exit code|usage)\b", re.M | re.I)
UNFINISHED = "did not finish"
INBOX = re.compile(r"\[sent \S+Z\b[^\]\n]*\] from ")  # a message as peer_inbox prints it
PROMPTED = re.compile(r"^\s*\[fleet message from (?:[^\]\n]*\])?")  # and as OpenCode gets it, each one a prompt
PEER = re.compile(r"<cross-session-message\b[^>]*>(.*)</cross-session-message", re.S)
KIT_TEXT = re.compile(r"^\s*(?:\[fleet\b|\(fleet:|/goal\b|<(?:local-command-|task-notification|codex_internal))")
STANDING = re.compile(r"\b(?:from now on|going forward|always|never|every time|whenever|stop (?:asking|sending|doing|showing)"
                      r"|don.t ever|by default|in (?:the )?future)\b", re.I)
REF = re.compile(r"\bq\d{1,5}\b|#\d{2,5}\b|\br\d{1,3}\b|\b[a-z][a-z0-9]+(?:-[a-z0-9]+){2,}\b")  # an id or a lane's name


# ---------------------------------------------------------------- what a transcript says

def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict))
    return ""


def table(v):
    return v if isinstance(v, dict) else {}


def own(text):
    """What a compact or the kit's goal re-arm leaves in the transcript. Any other slash command is someone's input:
    its arguments can hold an answer."""
    return bool(OWN_TEXT.match(text) or text.lstrip().startswith("<command-") and OWN_COMMAND.search(text))


def words(text, human=True):
    """("inbox", text) for an inbox read, ("message", text) for one message that came by itself, ("human", text) for
    what a person typed."""
    if PROMPTED.match(text):
        return [("message", PROMPTED.sub("", text))]  # who sent it is no open item
    out = [("inbox", text)] if INBOX.search(text) else []
    return out + ([("human", text)] if human and not own(text) and not KIT_TEXT.match(text) else [])


def claude_words(text, origin):
    """words() of a prompt Claude names the ORIGIN of. Another session's message has no inbox stamp; the note around it
    is Claude's own."""
    if origin == "peer":
        said = PEER.search(text)
        return [("message", said.group(1) if said else text)]
    return words(text, origin == "human" or not origin and text.lstrip().startswith("<command-"))  # typed: /x ARGUMENTS


def claude(rows):
    """("in", at) something came in, ("call", at, tool, input[, id]), ("result", id, whether it says it wrote),
    ("context", tokens, at), ("compact", at), ("text", what the session said), and words(): oldest first."""
    for r in rows:
        at = cl.epoch(r.get("timestamp") or 0)
        if r.get("type") == "system" and r.get("subtype") == "compact_boundary":
            yield "compact", at
            continue
        if r.get("type") == "queue-operation":
            if r.get("operation") == "enqueue" and not own(text_of(r.get("content"))):
                yield "in", at
            continue
        origin = table(r.get("origin")).get("kind")
        if r.get("isSidechain") is True or r.get("isCompactSummary") is True:
            continue
        if r.get("type") == "attachment":  # typed or sent while a turn ran
            a = table(r.get("attachment"))
            if a.get("type") == "queued_command":
                yield from claude_words(text_of(a.get("prompt")), table(a.get("origin")).get("kind"))
            continue
        if r.get("isMeta") is True and origin != "peer":
            continue
        m = table(r.get("message"))
        body = m.get("content")
        blocks = [b for b in body if isinstance(b, dict)] if isinstance(body, list) else []
        if r.get("type") == "assistant":
            u = table(m.get("usage"))
            used = sum(cl.num(u.get(k)) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            if used:
                yield "context", used, at
            for b in blocks:
                if b.get("type") == "text":
                    yield "text", str(b.get("text") or "")
                if b.get("type") == "tool_use":
                    yield "call", at, b.get("name"), b.get("input"), b.get("id")
        elif r.get("type") == "user":
            results = [b for b in blocks if b.get("type") == "tool_result"]
            for b in results:
                said = text_of(b.get("content"))
                yield "result", b.get("tool_use_id"), bool(b.get("is_error") is not True and WROTE.search(said)
                                                           and not FAILED.search(said))
                yield from words(said, False)
            if not results and not own(text_of(body)):
                yield "in", at
                yield from claude_words(text_of(body), origin)


def came_in(at, text):
    """A prompt on a CLI that does not say who typed it: whatever is not the kit's counts as a person's."""
    return [] if own(text) else [("in", at)] + words(text)


def codex(rows):
    for r in rows:
        at, p = cl.epoch(r.get("timestamp") or 0), table(r.get("payload"))
        t = p.get("type")
        if r.get("type") == "compacted":
            yield "compact", at
        elif t in ("function_call", "custom_tool_call", "local_shell_call"):
            yield "call", at, p.get("name"), p.get("arguments") or p.get("input") or p.get("action")
        elif t in ("function_call_output", "custom_tool_call_output"):
            yield from words(text_of(p.get("output")), False)
        elif t == "user_message":  # older versions
            yield from came_in(at, str(p.get("message") or ""))
        elif t == "agent_message":
            yield "text", str(p.get("message") or "")
        elif t == "item_completed":
            item = table(p.get("item"))
            if item.get("type") == "UserMessage":
                yield from came_in(at, text_of(item.get("content")))
            elif item.get("type") == "AgentMessage":
                yield "text", text_of(item.get("content"))
        elif t == "token_count":
            used = cl.num(table(table(p.get("info")).get("last_token_usage")).get("input_tokens"))
            if used:
                yield "context", used, at


def kiro(rows):
    for r in rows:
        at, p = cl.epoch(r.get("timestamp") or 0), table(r.get("payload"))
        t = p.get("type")
        if t == "tombstone" and p.get("kind") == "summarization":
            yield "compact", at
        elif t == "tool_call":
            yield "call", at, p.get("toolName"), p.get("args")
        elif t == "tool_result":
            yield from words(text_of(p.get("content")), False)
        elif t == "assistant":
            yield "text", text_of(p.get("content"))
        elif t == "user":
            yield from came_in(at, text_of(p.get("content")))
        elif t == "session_metadata" and p.get("key") == "contextUsage":
            used = cl.num(table(p.get("value")).get("usagePercentage"))
            if used:
                yield "context", int(used * KIRO_WINDOW / 100), at


def agy(rows):
    for r in rows:
        at, content = cl.epoch(r.get("created_at") or 0), text_of(r.get("content"))
        if r.get("type") == "CHECKPOINT":
            if content.startswith("# Resuming from a compaction"):
                yield "compact", at
        elif r.get("type") == "USER_INPUT":
            yield from came_in(at, re.sub(r"^\s*<USER_REQUEST>\s*", "", content.partition("</USER_REQUEST>")[0]))
        elif r.get("type") == "PLANNER_RESPONSE":
            used = cl.num(r.get("input_tokens")) + cl.num(r.get("cache_read_tokens"))
            if used:
                yield "context", used, at
            yield "text", content
            for c in r.get("tool_calls") or []:
                yield "call", at, table(c).get("name"), table(c).get("args")
        else:  # a tool's output has a row type of its own per tool
            yield from words(content, False)


def opencode(messages):
    for m in messages:
        info = table(table(m).get("info"))
        clock = table(info.get("time"))
        at = cl.epoch(clock.get("created") or 0)
        parts = [p for p in table(m).get("parts") or [] if isinstance(p, dict)]
        if info.get("role") == "user":
            if not any(p.get("type") == "compaction" for p in parts):
                yield "in", at
                for p in parts:
                    if p.get("type") == "text" and p.get("synthetic") is not True:
                        yield from words(str(p.get("text") or ""))
        elif info.get("role") != "assistant":
            continue
        elif info.get("summary") is True:
            if clock.get("completed") and not info.get("error"):
                yield "compact", cl.epoch(clock["completed"])
        else:
            if cl.opencode_used(info):
                yield "context", cl.opencode_used(info), at
            for p in parts:
                if p.get("type") == "text":
                    yield "text", str(p.get("text") or "")
                if p.get("type") == "tool":
                    s = table(p.get("state"))
                    yield "call", cl.epoch(table(s.get("time")).get("start") or clock.get("created") or 0), \
                        p.get("tool") or p.get("name"), s.get("input")
                    yield from words(str(s.get("output") or ""), False)


READERS = {"claude": claude, "codex": codex, "kiro": kiro, "agy": agy}


def command_of(given):
    if isinstance(given, str):
        try:
            given = json.loads(given)
        except ValueError:
            return given
    if isinstance(given, dict):
        c = given.get("command") or given.get("cmd") or given.get("CommandLine") or ""
        return " ".join(map(str, c)) if isinstance(c, list) else str(c)
    return ""


CODE_CALL = re.compile(r"\btools\.(\w+)\s*\(")
CODE_COMMAND = re.compile(r"""^\s*text\(await tools\.exec_command\(\{\s*cmd:\s*("(?:[^"\\\n]|\\.)*"|`[^`$\\]*`)"""
                          r"""(?:,\s*(?:workdir|yield_time_ms|max_output_tokens):\s*(?:"[^"\\]*"|\d+))*\s*,?\s*\}\)\);?\s*$""")


def unwrap(tool, given):
    """Codex's `exec` runs a small script that calls the tools. One that only sends, or is one plain command, is judged
    as that; any other stays the script it is, which is work."""
    if tool != "exec" or not isinstance(given, str):
        return tool, given
    names = CODE_CALL.findall(given)
    if len(names) == 1 and OUTGOING.search(names[0]):
        return names[0], {}
    m = CODE_COMMAND.match(given)
    if m:
        text = m.group(1)
        try:
            return "shell", {"command": json.loads(text) if text[0] == '"' else text[1:-1]}
        except ValueError:
            pass
    return tool, given


def unquoted(c):
    """C with every quoted string emptied, read left to right as the shell does, or None: something in it runs a
    command of its own, or a quote is never closed."""
    out, i, quote = [], 0, ""
    while i < len(c):
        ch = c[i]
        if quote != "'" and (ch == "`" or c.startswith("$(", i)):
            return None
        if quote:
            if ch == quote:
                out.append(ch)
                quote = ""
            elif ch == "\\" and quote == '"':
                i += 1
        elif c.startswith("$'", i):  # its own escapes
            return None
        else:
            out.append(ch)
            if ch in "'\"":
                quote = ch
            elif ch == "\\":
                out.append("_")
                i += 1
        i += 1
    return None if quote else "".join(out)


def kind_of(tool, given):
    """What a call means for "is the state saved": "report" nothing new; "desk-write" and "desk-read" the decisions
    desk's own commands; else "work". A command is judged by its parts, and one odd part makes all of it work."""
    tool, given = unwrap(tool, given)
    if OUTGOING.search(str(tool)):
        return "report"
    if DESK_WRITE_TOOL.search(str(tool)):
        return "desk-write"
    if DESK_READ_TOOL.search(str(tool)):
        return "desk-read"
    c = command_of(given)
    if not c.strip():
        return "work"
    bare = unquoted(c)
    if bare is None:
        return "work"
    bare = bare.replace("2>&1", " ")
    bare = re.sub(r"(?<!\|)\|\s*(?:cut|grep|head|tail)\b[^|;&<>\n]*", " ", bare)  # only trims what the command prints
    if re.search(r"[<>]|(?<!&)&(?!&)", bare):  # a redirect or a background job
        return "work"
    seen = set()
    for part in re.split(r"&&|\|\||[;|\n]", bare):
        part = re.sub(r"^\s*for \w+ in [\w\s-]+$|^\s*done\s*$|^\s*do\s", " ", part)  # several calls closed in one loop
        desk = DESK.match(part)
        if desk:
            seen.add("desk-write" if WRITES.match(desk.group(1)) else "desk-read")
        elif not QUIET.match(part):
            return "work"
    return "desk-write" if "desk-write" in seen else "desk-read" if seen else "report"


def unnamed(refs, text):
    """The REFS that TEXT does not name."""
    text = text.lower()
    return {r for r in refs if not re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(r), text)}


def flat(text):
    return " ".join(text.split())


def launch_text(name):
    """What the kit launched NAME with, as its first prompt may read: with and without the /goal in front. A brief full
    of "never" is no instruction that someone typed, and it stays on disk."""
    try:
        with open(os.path.join(mesh.state_dir(), "launch", mesh._check_name(name) + ".txt"), errors="replace") as fh:
            text = flat(fh.read())
    except (OSError, ValueError):
        return ()
    return text, re.sub(r"^/\S+ ", "", text)


def measure(events, launched=()):
    """Epochs of the last work, of the last thing DECIDE has to write down (`owed`: work that is no desk command), of its
    last desk command that writes, and of the last compact; the tokens in the context: 0 right after a compact, None when
    nothing said it. A desk command counts as one that wrote once its result says so. `called` is the last model call;
    `back` the context at the first one after the last compact. Since that compact: `refs`, what the last inbox read
    and the messages that came by themselves named and the session did not name since; `rule`, a person typed a
    standing instruction; `asks`, its last text asks."""
    wrote = {}
    read, single = set(), set()  # ids still open: of the last inbox read, of messages that came one by one
    out = {"work": 0.0, "owed": 0.0, "desk": 0.0, "compact": 0.0, "context": None, "called": 0.0, "back": None,
           "rule": False, "asks": False}
    for e in events:
        if e[0] == "context":
            out["context"], out["called"] = e[1], max(out["called"], e[2])
            if out["back"] is None and out["compact"]:
                out["back"] = e[1]
            continue
        if e[0] == "inbox":  # one read prints every message that waited
            read = set(REF.findall(e[1].lower()))
        if e[0] == "message":
            single |= set(REF.findall(e[1].lower()))
        if e[0] in ("inbox", "message"):
            continue
        if e[0] == "human":
            out["rule"] = out["rule"] or bool(STANDING.search(e[1])) and flat(e[1]) not in launched
            continue
        if e[0] == "text":
            if e[1].strip():
                read, single = unnamed(read, e[1]), unnamed(single, e[1])
                out["asks"] = e[1].rstrip(" \t\r\n*_`\"')").endswith("?")
            continue
        if e[0] == "compact":
            out["compact"], out["context"] = max(out["compact"], e[1]), 0
            read, single = set(), set()
            out.update(back=None, rule=False, asks=False)
            continue
        if e[0] == "result":
            if e[2] and e[1] in wrote:
                out["desk"] = max(out["desk"], wrote[e[1]])
            continue
        if e[0] == "call" and (read or single):
            read, single = (unnamed(refs, json.dumps(e[3])) for refs in (read, single))
        kind = "work" if e[0] == "in" else kind_of(e[2], e[3])
        if kind == "report":
            continue
        out["work"] = max(out["work"], e[1])
        if kind == "work":
            out["owed"] = max(out["owed"], e[1])
        elif kind == "desk-write":
            wrote[e[4] if len(e) > 4 else None] = e[1]
    out["refs"] = read | single
    return out


def read_session(entry, f):
    """measure() of a session, or None: it can't be read."""
    launched = launch_text(entry.get("name") or "")
    try:
        if entry.get("cli") == "opencode":
            got = cl.oc_messages({k: entry.get(k) for k in ("name", "port", "session_id", "opencodeApi")})
            return None if got is None else measure(opencode(got), launched)
        return measure(READERS[entry["cli"]](cl.rows(f["file"])), launched) if f.get("file") else None
    except Exception:  # noqa: BLE001  one odd row must not end the tick for the others; the dry run names the session
        return None


# ---------------------------------------------------------------- one record per session

def record_path(name):
    return os.path.join(mesh.state_dir(), "idle-compact", mesh._check_name(name) + ".json")


def record(name, sid):
    """What we did to this session before, {} for another session. fleet_compact_loop and fleet-lifecycle read it too."""
    d = cl.read_json(record_path(name))
    return d if d.get("session_id") == sid else {}


def write_record(name, d):
    os.makedirs(os.path.dirname(record_path(name)), exist_ok=True)
    mesh._atomic_write(record_path(name), json.dumps(d) + "\n")


# ---------------------------------------------------------------- why not

def is_saved(name, entry, got):
    """The session's state was written down after its last work."""
    if entry.get("role") == "decide":
        return got["desk"] > 0 and got["desk"] >= got["owed"]
    at, note = 0.0, os.path.join(mesh.state_dir(), "handoff", name + ".md")
    goal = os.path.expanduser(str(entry.get("goalFile") or ""))
    try:
        with open(note, errors="replace") as fh:
            if not fh.readline().startswith("Was: "):  # `fleet handoff` starts its excerpt with that
                at = os.stat(note).st_mtime
    except OSError:
        pass
    if goal:
        try:
            at = max(at, os.stat(goal).st_mtime)
        except OSError:
            pass
        # `fleet-goal wait` passed after the last edit: the lane said its goal file holds everything
        mark = os.path.join(mesh.state_dir(), "goal-wait", name + ".json")
        d = cl.read_json(mark)
        try:
            if os.path.realpath(str(d.get("goal"))) == os.path.realpath(goal) \
                    and abs(cl.num(d.get("goalMtime")) - os.stat(goal).st_mtime) < 0.001:
                at = max(at, os.stat(mark).st_mtime)
        except OSError:
            pass
    return at >= got["work"]


def fleet_wide():
    """Why nothing at all may be compacted now, or None: a send, a sign-in, or a command that moves the whole fleet."""
    for i in pause.scan_outbox() + pause.scan_auth() + pause.scan_commands():
        if i["block"] and (i["kind"] in ("send", "hand-press", "sign-in", "auth-lock", "tmux-restart", "restart", "update")
                           or (i["kind"], i["name"]) == ("command", "desks")):
            return i["what"]
    return None


def lane_busy(name, entry, f, held):
    """A side run, browser job, push or lifecycle command of this lane. held: we hold its lifecycle lock ourselves."""
    pane = str(entry.get("pane") or "").lstrip("%")
    for i in pause.scan_sides() + pause.scan_browser() + pause._pushes(mesh, [f]) + pause.scan_commands():
        if i["kind"] in ("side", "browser-job"):
            mine = i.get("lane") == name
        elif i["kind"] in ("publish", "move", "desk-restart", "goal-rearm"):
            mine = i["name"] == name
        elif i["kind"] == "command":
            mine = i["name"] == name and not held
        else:
            mine = i["kind"] == "typing" and i["name"].lstrip("%") == pane and not held
        if mine:
            return i["what"]
    return None


def look(pane, name, cli, dry):
    """fleet_mesh.restart_idle's (idle, why). It answers agy's survey with a key, so a dry run stops before that."""
    if dry and cli == "agy":
        got = mesh._read_screen(pane)
        if got and got[0] is not None and mesh.agy_survey(got[0].split("\n")):
            return False, mesh.AGY_SURVEY_WHY
    return mesh.restart_idle(pane, name)


def not_ours(name, entry, f, held=False):
    """What no compact gets past, whoever asks for it: why there is no pane of ours to type into, or None."""
    if (entry.get("status") or "live") != "live":
        return "parked or stopped"
    why = mesh.hold_reason(name, entry)
    if why:
        return "held: %s" % why
    if not f.get("paneAlive") or not entry.get("pane") or not entry.get("session_id"):
        return "no live pane or session id"
    why = mesh.not_own_pane(name, entry)
    if why:
        return why
    if mesh.lane_parking(name) and not held:
        return "it is being parked"
    if mesh.swapped_session(entry):
        return "its Claude runs another session than the roster says"
    return None


AT_PANE = "someone is at its pane"


def at_pane(name, entry, f, typed=False, dry=False):
    """Why nothing may happen to NAME with its pane as it is now, or None: someone types there, its box holds text, or
    the screen is no empty prompt. fleet_keep_warm and fleet sleep ask the same."""
    if mesh.human_active(entry["pane"], HUMAN_QUIET):
        return AT_PANE
    if typed:
        return None
    why = pause._typed(mesh, f)
    if why:
        return why
    idle, why = look(entry["pane"], name, entry.get("cli"), dry)
    return None if idle else why


TURNS = {"dialog": "a question or permission prompt is open", "open": "in the middle of a turn"}


def not_resting(name, entry, f, held=False):
    """Why NAME is not a live session between two turns, or None. fleet_keep_warm asks the same. held: as in why_not()."""
    why = mesh.paused() or not_ours(name, entry, f, held)
    if why:
        return why
    if f.get("turn") in TURNS:
        return TURNS[f["turn"]]
    if f.get("turn") != "idle":
        return "can't tell whether a turn runs"
    return None


def why_not_asleep(name, entry, f, least, held=False, typed=False, dry=False):
    """why_not() for `fleet sleep` (issue #1077), which the human asked for: how long the session sat idle, its cache and
    whether its work was written down don't matter, and unread messages wait for the wake anyway. What was open is told
    in facts["open"]. facts["skip"]: no compact is needed. facts["busy"]: it may end by itself, so look again."""
    cli, info = entry.get("cli"), {"open": []}
    if entry.get("transport") == "acp":
        return "an ACP lane has no pane to compact", info
    if cli not in CLIS:
        return "%s can't be compacted from outside" % (cli or "an unknown CLI"), info
    if not dry and not pause.may_compact():  # fleet wake came: it changes the phase first
        return "the sleep ended", info
    why = not_ours(name, entry, f, held)
    if why:
        return why, info
    if f.get("turn") == "dialog":
        return TURNS["dialog"], info
    info["busy"] = True
    if f.get("turn") == "open":
        return TURNS["open"], info
    if cli == "claude" and mesh.compaction_busy(entry["session_id"]):
        return "a compact is queued or running", info
    if cli != "opencode" and not f.get("file"):
        info.update(busy=False, skip=True)
        return "no conversation yet", info
    got = read_session(entry, f)
    if got is None:
        info["busy"] = False
        return "its transcript can't be read", info
    info.update(got, lastActive=f.get("lastActive"))
    if not got["work"]:
        info.update(busy=False, skip=True)
        return "no conversation yet", info
    # before "can't tell": agy's newest row after a compact is one that no reader calls an idle turn
    if got["compact"] >= got["work"]:
        info.update(busy=False, skip=True)
        return "already compacted since its last work", info
    if f.get("turn") != "idle":
        return "can't tell whether a turn runs", info
    if got["context"] is not None and got["context"] < least:
        info.update(busy=False, skip=True)
        return "small: %s tokens, under %s" % (cl.tokens(got["context"]), cl.tokens(least)), info
    if f.get("shell") and not watches(f):
        return "a background command runs", info
    why = lane_busy(name, entry, f, held) or fleet_wide()
    if why:
        return why, info
    info["busy"] = False
    unread = mesh.unread_count(name)
    info["open"] = [w for w in (
        "%d unread message(s)" % unread if unread else "",
        "its goal has to be typed back" if mesh.read_owed(name) else "",
        "a message named %s and it did not since" % ", ".join(sorted(got["refs"])[:3]) if got["refs"] else "",
        "someone typed a standing instruction since its last compact" if got["rule"] else "",
        "its last text ends in a question" if got["asks"] else "",
        "a DECIDE on %s gets no steer on what its summary must keep" % cli
        if entry.get("role") == "decide" and cli != "claude" else "") if w]
    why = at_pane(name, entry, f, typed, dry)
    info["busy"] = why == AT_PANE  # they may be done in a minute; text left in the box stays
    return why, info


def watches(f):
    """Every background task of this Claude lane is a Monitor: a compact leaves those running."""
    try:
        tasks = pause.tasks_of(f)
    except Exception:  # noqa: BLE001  unreadable: it counts as a command
        return False
    return bool(tasks) and all(t.get("tool") == "Monitor" for t in tasks)


def why_not(name, entry, f, limits, held=False, typed=False, dry=False, mine=None):
    """(None, facts) when this session can be compacted now, else (why, facts).
    held: the lane's lifecycle lock is ours. typed: our own /compact is in the box, so the caller looks at the box.
    mine: the `at` of the record this very try wrote, which is no earlier try."""
    now, info = time.time(), {}
    after, least = limits
    cli = entry.get("cli")
    if cli not in CLIS:
        return "%s can't be compacted from outside" % (cli or "an unknown CLI"), info
    if entry.get("transport") == "acp":
        return "an ACP lane has no pane to compact", info
    if entry.get("role") == "decide" and cli != "claude":  # only Claude Code runs roles/decide.precompact.txt
        return "a DECIDE on %s gets no steer on what its summary must keep" % cli, info
    why = not_resting(name, entry, f, held)
    if why:
        return why, info
    if f.get("shell"):
        return "a background command or Monitor runs", info
    if mesh.unread_count(name):
        return "unread messages", info
    if mesh.read_owed(name):
        return "its goal has to be typed back first", info
    if now - (f.get("lastActive") or 0) < after:
        return "idle for %dm of %dm" % (max(0, now - (f.get("lastActive") or 0)) // 60, after // 60), info
    why = lane_busy(name, entry, f, held)
    if why:
        return why, info
    if cli == "claude" and mesh.compaction_busy(entry["session_id"]):
        return "a compact is queued or running", info
    got = read_session(entry, f)
    if got is None or not got["work"]:
        return "its transcript can't be read", info
    info.update(got, lastActive=f.get("lastActive"))
    old = record(name, entry["session_id"])
    if got["compact"] >= got["work"]:
        return "already compacted since its last work", info
    if old.get("work", 0) >= got["work"] and (mine is None or old.get("at") != mine):
        return "already tried since its last work (%s)" % old.get("result"), info
    if now - got["work"] < after:
        return "idle for %dm of %dm" % (max(0, now - got["work"]) // 60, after // 60), info
    if got["context"] is None:
        return "its context size can't be read", info
    if got["context"] < least:
        return "context %s tokens, under %s" % (cl.tokens(got["context"]), cl.tokens(least)), info
    import fleet_keep_warm  # issue #1076; it imports this module, and says nothing while roles.toml leaves it off
    warmed, next_one = fleet_keep_warm.for_compact(name, entry, got)
    if next_one:
        return "it is kept warm, so its next turn is cheap as it is", info
    if now - max(got["called"], warmed) >= CACHE:
        return "its last model call is over an hour old, so its prompt cache is gone", info
    if not is_saved(name, entry, got):
        return "its goal file or handoff is older than its last work", info
    if got["refs"]:
        return "a message named %s, and it did not since" % ", ".join(sorted(got["refs"])[:3]), info
    if got["rule"]:
        return "someone typed a standing instruction since its last compact", info
    if got["asks"]:
        return "its last text ends in a question", info
    why = at_pane(name, entry, f, typed, dry)
    return why, info


# ---------------------------------------------------------------- the compact

def lifecycle(*args):
    p = subprocess.run([LIFECYCLE] + list(args), capture_output=True, text=True, timeout=300,
                       env=dict(os.environ, FLEET_STATE=mesh.state_dir()))
    if p.returncode:
        raise OSError("fleet-lifecycle %s: %s" % (args[0], (p.stderr.strip().splitlines() or ["rc=%d" % p.returncode])[-1]))
    return json.loads(p.stdout)


def facts(names=None, keep=False):
    """{name: its lane facts}. NAMES: only these; the timer jobs give theirs, so that no other lane is read (#1204).
    keep: the next run may use what this one read ($FLEET_STATE/tick-cache/). Without it nothing is written."""
    how = (["keep"] if keep else []) + ([] if names is None else ["--names"] + list(names))
    return {f["name"]: f for f in lifecycle("all-facts", "files", *how)}


def ask_opencode(entry, still, got):
    """OpenCode v1 draws no prompt that the typer knows, but its server compacts a session on request: a summary by the
    model of the session's last prompt, and no turn after it. It answers when the summary is done, so the request stays
    open in a thread while the caller watches for the record. An error that comes later lands in GOT."""
    sid = entry["session_id"]
    try:
        asks = [m["info"] for m in cl.http(entry["port"], "/session/%s/message" % sid, timeout=15)
                if table(table(m).get("info")).get("role") == "user"]
        model = table(asks[-1].get("model")) if asks else {}
        body = {"providerID": model["providerID"], "modelID": model["modelID"], "auto": False}
    except (OSError, ValueError, KeyError, TypeError):
        return "no", "its server does not say which model it runs"
    if not still():
        return "no", "not idle any more"

    def ask():
        try:
            cl.http(entry["port"], "/session/%s/summarize" % sid, body, timeout=WAIT)
        except (OSError, ValueError) as e:
            got.append(e)

    t = threading.Thread(target=ask, daemon=True)
    t.start()
    t.join(2)
    if got and isinstance(got[0], urllib.error.HTTPError):
        return "no", "its server answered HTTP %d" % got[0].code
    return ("maybe", str(got[0])[:200]) if got else ("sent", "")


def type_compact(name, entry, still, late):
    """("sent"|"maybe"|"no", why): whether the CLI has the request."""
    if entry.get("cli") == "opencode" and entry.get("opencodeApi") == "v2":
        if not still():
            return "no", "not idle any more"
        p = subprocess.run([sys.executable, os.path.join(HERE, "fleet_opencode.py"), "compact", name, str(entry["port"]),
                            entry["session_id"]], capture_output=True, text=True, timeout=60)
        return ("sent", "") if p.returncode == 0 else ("maybe", (p.stderr or p.stdout).strip()[-200:] or "no answer")
    if entry.get("cli") == "opencode":
        return ask_opencode(entry, still, late)
    ok, detail = mesh.type_wake(entry["pane"], "/compact", entry.get("cli"), still)
    if ok and not detail.startswith("skipped"):
        return "sent", ""
    if mesh.MAYBE_SENT in detail:  # Enter was pressed and not seen to go: the compact may run
        take_back(entry["pane"])
        return "maybe", detail
    return "no", detail


def take_back(pane):
    """Our unsent /compact out of the box, also when it is drawn late. A box with anything else in it stays as it is.
    True: the box was seen without it."""
    box, end = None, time.time() + mesh._env_float("FLEET_IDLE_COMPACT_TAKE_BACK", 3)
    with mesh._PaneLock(pane) as got:
        while got and time.time() < end:
            box = mesh._box(pane, "/compact")[0]
            if box and mesh._squash(box) == "/compact":
                return bool(mesh._clear_ours(pane, "/compact"))
            time.sleep(0.1)
    return box is not None


def cut_prompt(messages, began):
    """The text of the prompt that our OpenCode compact cut off, or None. A prompt that lands between the last look and
    the request starts a turn, and the server puts the compact into it: the turn then ends with the summary, unanswered
    (seen on 1.19.0). One that lands while the summary is written is answered after it."""
    ask, open_turn = None, False
    for m in messages:
        info, parts = table(table(m).get("info")), table(m).get("parts") or []
        if cl.epoch(table(info.get("time")).get("created") or 0) < began or any(
                table(p).get("type") == "compaction" for p in parts):
            continue
        if info.get("summary") is True:
            return ask if open_turn else None
        if info.get("role") == "user":
            ask, open_turn = text_of([p for p in parts if table(p).get("type") == "text"]), True
        elif info.get("role") == "assistant":
            open_turn = info.get("finish") == "tool-calls" or not table(info.get("time")).get("completed")
    return None


def ask_again(name, entry, began):
    """Send a prompt that our compact cut off once more. False: it could not be sent, so the next run tries again."""
    try:
        lane = {k: entry.get(k) for k in ("port", "session_id", "opencodeApi")}
        got = cl.oc_messages(dict(lane, name=name))
        if got is None:
            raise ValueError("its messages can't be read")
        text = cut_prompt(got, began)
        if text is None:
            return True
        if mesh.pause_hold(name):
            return False
        text = "[fleet] This message came in just as your context was compacted, which cut your turn off. " \
               "Carry on with it; steps you already took are in the summary.\n\n" + text
        if entry.get("opencodeApi") == "v2":
            import fleet_opencode
            fleet_opencode.send_prompt(name, entry["port"], entry["session_id"], text)
        else:
            doc, agent = {"parts": [{"type": "text", "text": text}]}, mesh.launch_agent(name)
            if agent:
                doc["agent"] = agent
            cl.http(entry["port"], "/session/%s/prompt_async" % entry["session_id"], doc)
    except Exception as e:  # noqa: BLE001  the prompt stays owed, whatever the server or its client threw
        mesh.log("idle-compact %s: could not send the cut prompt again (%s)" % (name, e))
        return False
    mesh.log("idle-compact %s: sent the prompt that the compact cut off once more" % name)
    return True


def unfinished(rec):
    """Did the run that wrote this record die half way, or leave something for tidy?"""
    return bool(rec.get("result") == UNFINISHED or rec.get("owes") or rec.get("left"))


def tidy(name, entry):
    """After a run that died half way: its /compact may still sit in the box, where no wake gets past it, and a prompt
    it cut off is unanswered. Leaves the record saying that this idle spell had its try."""
    import fleet_move
    rec = record(name, entry.get("session_id"))
    if not unfinished(rec) or mesh.lane_parking(name):
        return
    try:
        with fleet_move.lane_lock(name):
            rec = record(name, entry.get("session_id"))
            if entry.get("cli") == "opencode":
                held = mesh.pause_hold(name)
                rec["owes"] = not ask_again(name, entry, rec["at"])
                if rec["owes"] and not held:
                    rec["tries"] = rec.get("tries", 0) + 1
                    if rec["tries"] >= TRIES:
                        rec["owes"] = False
                        mesh.log("idle-compact %s: gave up on the cut prompt after %d tries" % (name, TRIES))
            elif not entry.get("pane") or mesh.not_own_pane(name, entry) or mesh.human_active(entry["pane"], HUMAN_QUIET):
                return
            else:
                rec["tries"] = rec.get("tries", 0) + 1
                rec["left"] = not take_back(entry["pane"]) and rec["tries"] < TRIES
            if rec["result"] == UNFINISHED:
                rec["result"] = UNFINISHED + ", tidied up"
            write_record(name, rec)
    except fleet_move.Refused:
        pass


def came_back(name, entry, f):
    """Log once how large the context was at the first model call after our compact: what the compact really saved."""
    rec = record(name, entry.get("session_id"))
    if rec.get("result") != "compacted" or "back" in rec or (f.get("lastActive") or 0) <= rec["quiet"]:
        return
    got = read_session(entry, f)
    if got and got["compact"] > rec["quiet"]:
        write_record(name, dict(rec, back=None))  # it compacted again before we looked: nobody knows any more
    elif got and got["back"]:
        write_record(name, dict(rec, back=got["back"]))
        mesh.log("idle-compact %s: came back at %s tokens (%s before the compact)" % (
            name, cl.tokens(got["back"]), cl.tokens(rec["context"])))


def compact(name, limits, told=None):
    """Compact NAME if every rule still holds under its lifecycle lock. (tried, line).
    told: `fleet sleep` asks (issue #1077), so the rules are why_not_asleep's; what happened is written into it."""
    import fleet_move
    try:
        with fleet_move.lane_lock(name):
            marker = mesh.parking_path(name)  # a goal re-arm, account dialog or limit answer must not type now
            if mesh.lane_parking(name):
                return False, "%s: it is being parked" % name
            os.makedirs(os.path.dirname(marker), exist_ok=True)
            mesh._atomic_write(marker, "%d idle-compact\n" % os.getpid())
            try:
                return _compact(name, limits, told)
            finally:
                try:
                    os.unlink(marker)
                except OSError:
                    pass
    except fleet_move.Refused as e:
        if told is not None:
            told.update(why=str(e), busy=True)
        return False, "%s: %s" % (name, e)


def _compact(name, limits, told=None):
    asked, late, began = [], [], time.time()

    def rules(typed=False):
        entry = mesh.load_roster().get(name) or {}
        f = facts([name]).get(name) or {}
        if told is not None:
            return why_not_asleep(name, entry, f, limits[1], held=True, typed=typed) + (entry,)
        why, info = why_not(name, entry, f, limits, held=True, typed=typed, mine=began)
        return why or fleet_wide(), info, entry

    def still():
        """Asked under the pane lock: before the paste, then before Enter, when the box holds our own text."""
        try:
            why, new, now_entry = rules(typed=bool(asked))
        except Exception as e:  # noqa: BLE001  no answer is a no: our text must not stay behind in the box
            why = "could not look again: %s" % (str(e) or e.__class__.__name__)[:200]
        if not why and (new["work"] != info["work"] or now_entry.get("session_id") != entry["session_id"]):
            why = "new work"
        if not why and asked:  # the look above took a moment: the box must still hold our text and nothing else
            box = mesh._box(entry["pane"], "/compact")[0]
            if box is None or box and mesh._squash(box) != "/compact":
                why = "something else was typed"
        asked.append(why)
        return not why

    why, info, entry = rules()
    if told is not None:
        told.update({k: info.get(k) for k in ("busy", "skip", "open", "context", "compact")}, why=why)
    if why:
        return False, "%s: %s" % (name, why)
    before = lifecycle("compact-state", name, "base")
    if before["count"] < 0:
        if told is not None:
            told["why"] = "its transcript can't be read"
        return False, "%s: its transcript can't be read" % name
    old = record(name, entry["session_id"])
    ran = (old.get("compacts") or [])[-20:]
    rec = {"session_id": entry["session_id"], "work": info["work"], "at": began, "context": info["context"],
           "lastActive": info["lastActive"], "quiet": 0, "result": UNFINISHED, "compacts": ran + [[began, began + WAIT]]}
    write_record(name, rec)  # before a key is typed: whatever happens now, this idle spell gets no second try
    sent, why = type_compact(name, entry, still, late)
    if sent == "no":
        why = next((w for w in asked if w), None) or why
        if not asked or asked[0]:  # refused before a key went: it may be tried again
            write_record(name, old or {"session_id": entry["session_id"]})
            if told is not None:
                told.update(why=why, busy=True)
            return False, "%s: %s" % (name, why)
        typed = entry.get("cli") != "opencode"
        if typed:
            take_back(entry["pane"])
        rec.update(result="not sent: %s" % why, compacts=ran, left=typed)  # a slow pane may draw it later still
        write_record(name, rec)
        if told is not None:
            told["why"] = rec["result"]
        return True, "%s: %s" % (name, rec["result"])
    poll = mesh._env_float("FLEET_IDLE_COMPACT_POLL", 1)
    end, state = time.time() + mesh._env_float("FLEET_IDLE_COMPACT_WAIT", WAIT), before
    while time.time() < end:
        over = bool(late) and isinstance(late[0], urllib.error.HTTPError)  # OpenCode gave up on it: one last look
        try:
            state = lifecycle("compact-state", name)
        except (ValueError, OSError, subprocess.SubprocessError):
            pass
        if state["count"] > before["count"] or state["fails"] > before["fails"] or over:
            break
        time.sleep(poll)
    if state["count"] > before["count"]:
        rec["result"] = "compacted"
    elif state["fails"] > before["fails"]:
        rec["result"] = "failed: %s" % state["why"]
    elif late and isinstance(late[0], urllib.error.HTTPError):
        rec["result"] = "failed: its server answered HTTP %d" % late[0].code
    else:
        rec["result"] = "not confirmed%s" % (": " + why if why else "")
        rec["left"] = entry.get("cli") != "opencode"  # the next run looks whether our text still sits in the box
    end = time.time() + SETTLE
    try:
        while time.time() < end and (facts([name]).get(name) or {}).get("turn") == "open":
            time.sleep(poll)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass  # the compact is over; its result still has to be written down
    # quiet: up to here the session's own clock moved because of us, not because it worked
    rec.update(quiet=time.time() + 2, compacts=ran + [[began, time.time() + 2]])
    try:
        got = read_session(entry, facts([name]).get(name) or {})
    except (OSError, ValueError, subprocess.SubprocessError):
        got = None
    if got and got["work"] > began:  # real work came while we watched
        if got["work"] > got["compact"]:
            rec["quiet"] = int(got["work"]) - 1  # from there on the clock is its own
        else:
            rec["lastActive"] = int(got["work"])
    if entry.get("cli") == "opencode":
        rec["owes"] = True
        write_record(name, rec)
        rec["owes"] = not ask_again(name, entry, began)
    write_record(name, rec)
    if told is not None:
        told.update(why=None if rec["result"] == "compacted" else rec["result"], done=rec["result"] == "compacted")
    return True, "%s: %s (context was %s tokens)" % (
        name, rec["result"], "unknown" if info["context"] is None else cl.tokens(info["context"]))


# ---------------------------------------------------------------- the commands

def sessions():
    """[(name, entry, limits or None)] of the live sessions."""
    s = roles.load(warn=False)[0]
    return [(n, e, roles.idle_compact(e.get("role") or "worker", s)) for n, e in sorted(mesh.load_roster().items())
            if isinstance(e, dict) and (e.get("status") or "live") == "live"]


def alone(step, name, *rest, **named):
    """One session's trouble is not the others'."""
    try:
        return step(name, *rest, **named)
    except Exception as e:  # noqa: BLE001
        mesh.log("idle-compact %s: %s: %s" % (name, type(e).__name__, str(e)[:200]))
        return None


def tick():
    """At most one session. Prints one line when it did something."""
    rows = [r for r in sessions() if r[2]]
    if not rows or mesh.paused() or fleet_wide():
        return 0
    for name, entry, _ in rows:
        alone(tidy, name, entry)
    seen = facts([r[0] for r in rows], keep=True)
    for name, entry, _ in rows:
        alone(came_back, name, entry, seen.get(name) or {})
    for name, entry, limits in rows:
        got = alone(why_not, name, entry, seen.get(name) or {}, limits)
        if got is None or got[0]:
            continue
        tried, line = compact(name, limits)
        mesh.log("idle-compact %s" % line)
        if tried:
            print("%s idle-compact %s" % ("OK" if ": compacted" in line else "WARN", line))
            break
    return 0


def dry_run(as_json=False):
    rows, wide, seen, out = sessions(), None, {}, []
    if any(r[2] for r in rows):
        wide, seen = fleet_wide(), facts([r[0] for r in rows])
    for name, entry, limits in rows:
        role, info = entry.get("role") or "worker", {}
        if limits:
            why, info = alone(why_not, name, entry, seen.get(name) or {}, limits, dry=True) or (
                "it could not be checked, see fleet.log", {})
            why = why or wide
        else:
            why = "off: roles.toml [idle_compact] names no time for %s" % role
        out.append({"name": name, "cli": entry.get("cli"), "role": role, "compact": not why, "why": why,
                    "context": info.get("context")})
    if as_json:
        print(json.dumps(out))
        return 0
    for r in out:
        print("skip    %s [%s]: %s" % (r["name"], r["cli"], r["why"]) if r["why"] else
              "COMPACT %s [%s] (context %s tokens)" % (r["name"], r["cli"], cl.tokens(r["context"])))
    if not out:
        print("no live session")
    return 0


def one_line(run, *args):
    try:
        return run(*args)
    except Exception as e:  # noqa: BLE001  fleet_outbox has its own error class; any error is one line
        print("FAIL idle-compact: %s" % (str(e) or e.__class__.__name__)[:300])
        return 1


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet idle-compact", description="Compact idle desks and lanes (issue #1062).")
    ap.add_argument("cmd", nargs="?", choices=("tick",))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    o = ap.parse_args(argv)
    if o.dry_run:
        return one_line(dry_run, o.json)
    if o.cmd != "tick":
        ap.error("--dry-run, or tick (the schedule's)")
    if os.environ.get("FLEET_ROLE", "") not in ("", "route"):
        print("FAIL idle-compact tick: only the schedule, ROUTE or the human does that", file=sys.stderr)
        return 1
    if not roles.idle_compact_roles():
        return 0
    d = os.path.join(mesh.state_dir(), "idle-compact")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, ".lock"), "a") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)  # one session at a time in the whole fleet
        except OSError:
            return 0
        return one_line(tick)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
