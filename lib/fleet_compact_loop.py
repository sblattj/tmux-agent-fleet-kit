#!/usr/bin/env python3
"""Issue #975: a lane that compacts again and again with no progress. fleet tick and its 2-minute job (tick --hooks-only)
run `fleet_compact_loop.py tick` with the live worker lanes as JSON on stdin; bin/fleet-lifecycle compact_loop_tick
picks them and finds their transcripts.

Progress is a finished tool call whose (tool, input, output) this session has not seen before. A failed call, or the
same read with the same result, is not progress, and neither is text. A lane trips when
  - `[compact_loop] limit` (roles.toml, kit default 3) compactions in a row had no progress before them or since, or
  - OpenCode v1 only: the session's first request was already past the point OpenCode compacts at, and the latest one
    still is. Every step then ends in a compaction, so there is nothing to wait for.
Only compactions since the lane's last launch or reopen count, so the /compact of a park never does, and Claude's
manual ones never do. Known limit: a loop whose tool calls keep giving new results is not caught by the count (one repeated call is: see repeats).

On a trip, in this order: an OpenCode v1 lane's goal loop is halted (the goal plugin's own `/goal halt`) and its open
turn aborted; the roster row gets `stalled`; ROUTE and DECIDE get one COMPACT-LOOP line each. Every other CLI (and
OpenCode v2) has no halt the kit can send from outside without typing into a busy pane, so the lane is marked and told
about, and the line says NOT stopped. The mark goes away on progress, or after a reopen. A lane told about once is told
about again only after it was stopped and looped `limit` times more, or at twice the count when it was not stopped.

Issue #982: a loop that never compacts. The lane's latest calls being the same one, with the same input and the same
result, `[compact_loop] repeats` (kit default 4) times or more in a row, with no file changed in its directory since the
first, sends ROUTE and DECIDE one REPEAT-LOOP line. Report only: the lane is not stopped or marked. Not counted: a result
that changes, and a call that waits (WAITS below). The same call is told about once per launch or reopen, unless another
one looped in between.

State: $FLEET_STATE/compact-loop/NAME.json. Prints one `WARN COMPACT-LOOP ...` line per stalled lane and one
`WARN REPEAT-LOOP ...` line per repeating one.
"""
import collections
import datetime
import fcntl
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.request
from http.client import HTTPException

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

OPENCODE_OUTPUT_MAX = 32000   # OpenCode's own cap on the output it reserves
OPENCODE_RESERVED = 20000     # what it keeps free under a model's input limit
MARKERS = {"claude": b'"compact_boundary"', "codex": b'"compacted"', "kiro": b'"summarization"',
           "agy": b"# Resuming from a compaction"}
# what changes between two runs of the same call: Codex and agy write times and ids into every result
NOISE = re.compile(r'(?:chunk[_ ]id|wall[_ ]time(?:_seconds)?|duration_seconds)\W{1,8}[\w.+-]+|'
                   r'(?:Created|Completed) At: [\dT:.+Z-]+', re.I)
# the `..` line of `ls -la` is the parent directory's clock: not a change in what was listed (#982)
PARENT_DIR = re.compile(r"^d[rwxsStT-]{9}\S*\s.* \.\.(?:\n|$)", re.M)
# a call made to wait: an inbox read, a background task's output, a goal or sign-in wait, a command that sleeps
WAIT_TOOLS = re.compile(r"(?:^|[_.])(?:wait|wait_for|peer_inbox|TaskOutput|BashOutput|Monitor|sleep)$", re.I)
WAITS = re.compile(r"\bsleep\s*\(|\bsleep\s+[\d$]|\bsetTimeout\b|\bpeer_inbox\b|\bfleet-goal wait\b|"
                   r"\bfleet auth wait\b|\btmux wait-for\b|\bgh (?:run watch|pr checks .*--watch)|"
                   r"\bwrite_stdin\b.*\bchars\W{0,3}:\s*(?:\"\"|'')", re.S)
TOOK = re.compile(r"wall[_ ]time(?:_seconds)?\W{1,4}([\d.]+)", re.I)  # Codex writes it into the result
WAIT_SECONDS = 20       # a call that blocks this long is itself a wait (or real work), not an idle check
TAIL_BYTES = 1 << 20    # how much of a transcript's end the repeat check reads
REPEAT_FRESH = 600      # seconds since the last repeated call: an older run is a lane that stopped, not one that loops
MAX_FILES = 20000       # files looked at in the lane's directory for a change

Call = collections.namedtuple("Call", "key waits at tool")


def num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def epoch(v):
    if isinstance(v, (int, float)):
        return v / 1000.0 if v > 1e11 else float(v)
    try:
        d = datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return (d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)).timestamp()


def plain(result):
    """RESULT without the parent directory's line, in the shapes the CLIs keep it (text, or a list of text blocks)."""
    if isinstance(result, str):
        return PARENT_DIR.sub("", result)
    if isinstance(result, list):
        return [plain(x) for x in result]
    if isinstance(result, dict):
        return {k: plain(v) for k, v in result.items()}
    return result


def call_key(tool, given, result):
    text = NOISE.sub("", json.dumps([tool, given, plain(result)], sort_keys=True, default=str))
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def made(tool, given, result, at, took=0):
    text = given if isinstance(given, str) else json.dumps(given, default=str)
    waits = WAIT_TOOLS.search(str(tool)) or WAITS.search("%s %s" % (tool, text)) or took >= WAIT_SECONDS
    return Call(call_key(tool, given, result), bool(waits), epoch(at) if at else 0.0, str(tool))


# ---- events, oldest first: ("compact", at), ("call", Call) for a finished call, ("failed", Call), ("context", tokens)

def opencode_events(messages):
    for m in messages:
        info = m.get("info") if isinstance(m, dict) else None
        if not isinstance(info, dict) or info.get("role") != "assistant":
            continue
        clock = info.get("time") if isinstance(info.get("time"), dict) else {}
        if info.get("summary") is True:
            if clock.get("completed"):
                yield "compact", epoch(clock["completed"])
            continue
        used = opencode_used(info)
        if used:
            yield "context", used
        for p in m.get("parts") or []:
            s = p.get("state") if isinstance(p, dict) and p.get("type") == "tool" else None
            if not isinstance(s, dict) or s.get("status") not in ("completed", "error"):
                continue
            t = s.get("time") if isinstance(s.get("time"), dict) else {}
            at, took = t.get("start") or clock.get("created"), epoch(t.get("end") or 0) - epoch(t.get("start") or 0)
            result = s.get("output") or s.get("content") or s.get("error")
            yield "call" if s["status"] == "completed" else "failed", \
                made(p.get("tool") or p.get("name"), s.get("input"), result, at, took)


def opencode_used(info):
    t = info.get("tokens") if isinstance(info.get("tokens"), dict) else {}
    c = t.get("cache") if isinstance(t.get("cache"), dict) else {}
    return num(t.get("input")) + num(c.get("read")) + num(c.get("write"))


def rows(path, start=0):
    with open(path, "rb") as fh:
        if start:
            fh.seek(start - 1)
            fh.readline()  # the rest of the line START falls in
        for line in fh:
            try:
                r = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(r, dict):
                yield r


def claude_events(path, start=0):
    calls = {}
    for r in rows(path, start):
        if r.get("type") == "system" and r.get("subtype") == "compact_boundary":
            meta = r.get("compactMetadata") if isinstance(r.get("compactMetadata"), dict) else {}
            if meta.get("trigger") != "manual":
                yield "compact", epoch(r.get("timestamp"))
            continue
        m = r.get("message") if isinstance(r.get("message"), dict) else {}
        u = m.get("usage") if isinstance(m.get("usage"), dict) else {}
        used = sum(num(u.get(k)) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        if used:
            yield "context", used
        for b in m.get("content") if isinstance(m.get("content"), list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                calls[b.get("id")] = (b.get("name"), b.get("input"))
            elif b.get("type") == "tool_result" and b.get("tool_use_id") in calls:
                yield "failed" if b.get("is_error") is True else "call", \
                    made(*calls[b["tool_use_id"]], b.get("content"), r.get("timestamp"))


def codex_took(output):
    m = TOOK.search(output if isinstance(output, str) else json.dumps(output, default=str))
    try:
        return float(m.group(1)) if m else 0
    except ValueError:
        return 0


def codex_events(path, start=0):
    calls = {}
    for r in rows(path, start):
        p = r.get("payload") if isinstance(r.get("payload"), dict) else {}
        t = p.get("type")
        if r.get("type") == "compacted":
            yield "compact", epoch(r.get("timestamp"))
        elif t in ("function_call", "custom_tool_call"):
            calls[p.get("call_id")] = (p.get("name"), p.get("arguments") or p.get("input"))
        elif t in ("function_call_output", "custom_tool_call_output") and p.get("call_id") in calls:
            yield "call", made(*calls[p["call_id"]], p.get("output"), r.get("timestamp"), codex_took(p.get("output")))
        elif t == "token_count" and isinstance(p.get("info"), dict):
            last = p["info"].get("last_token_usage")
            if isinstance(last, dict) and num(last.get("input_tokens")):
                yield "context", num(last["input_tokens"])
            if num(p["info"].get("model_context_window")):
                yield "window", num(p["info"]["model_context_window"])


def kiro_events(path, start=0):
    calls = {}
    for r in rows(path, start):
        p = r.get("payload") if isinstance(r.get("payload"), dict) else {}
        if p.get("type") == "tombstone" and p.get("kind") == "summarization":
            yield "compact", epoch(r.get("timestamp"))
        elif p.get("type") == "tool_call":
            calls[p.get("toolCallId")] = (p.get("toolName"), p.get("args"))
        elif p.get("type") == "tool_result" and p.get("toolCallId") in calls:
            yield "failed" if p.get("success") is False else "call", \
                made(*calls[p["toolCallId"]], p.get("content"), r.get("timestamp"))


def agy_events(path, start=0):
    waiting = []  # agy has no call ids: results follow their PLANNER_RESPONSE in order
    for r in rows(path, start):
        content = r.get("content") or ""
        if r.get("type") == "CHECKPOINT":
            if str(content).startswith("# Resuming from a compaction"):
                yield "compact", epoch(r.get("created_at"))
        elif r.get("type") == "PLANNER_RESPONSE":
            waiting = [(c.get("name"), c.get("args")) for c in r.get("tool_calls") or [] if isinstance(c, dict)]
        elif waiting and r.get("type") != "USER_INPUT" and r.get("source") != "SYSTEM":
            call = waiting.pop(0)
            if r.get("status") in (None, "DONE"):
                yield "call", made(*call, content, r.get("created_at"))


FILE_EVENTS = {"claude": claude_events, "codex": codex_events, "kiro": kiro_events, "agy": agy_events}


def measure(events, since):
    """{streak, context, window}: compactions in a row since SINCE (epoch) with no progress, 0 once the open gap after
    the last one has some, and the context the last step before the last compaction used."""
    seen, streak, progress, used, at_compact, window = set(), 0, False, None, None, None
    for kind, v in events:
        if kind == "context":
            used = v
        elif kind == "window":
            window = v
        elif kind == "call":
            progress = progress or v.key not in seen
            seen.add(v.key)
        elif kind == "failed":
            continue
        elif v >= since:
            streak = 0 if progress else streak + 1
            progress, at_compact = False, used
        else:
            streak, progress = 0, False
    return {"streak": 0 if progress else streak, "context": at_compact or used, "window": window}


def repeated(events, since):
    """(the latest call, how many times in a row it was made with the same result, when the first was) since SINCE."""
    last, n, first = None, 0, 0.0
    for kind, v in events:
        if kind not in ("call", "failed") or v.at < since:
            continue
        n, first = (n + 1, first) if last and v.key == last.key else (1, v.at)
        last = v
    return last, n, first


def changed_since(directory, at):
    """True when a file under DIRECTORY was written after AT. Dot entries (.git, the goal plugin's state) don't count."""
    left = MAX_FILES
    for base, dirs, files in os.walk(directory):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "node_modules"]
        for f in files:
            left -= 1
            if left < 0:
                return False
            try:
                if not f.startswith(".") and os.lstat(os.path.join(base, f)).st_mtime > at:
                    return True
            except OSError:
                pass
    return False


# ---- OpenCode v1 over the lane's own port

UNREAD = (OSError, ValueError, HTTPException)  # what http() raises: no answer, one that isn't JSON, one that is cut off


def http(port, path, body=None, timeout=5):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request("http://127.0.0.1:%s%s" % (port, path), data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw.decode("utf-8", "replace")) if raw.strip() else None


def compaction_point(port, provider, model):
    """The tokens at which OpenCode compacts this model (its own rule), or None: unknown limits, or compaction off."""
    try:
        cfg = http(port, "/config").get("compaction") or {}
        if cfg.get("auto") is False:
            return None
        for p in http(port, "/config/providers")["providers"]:
            if p.get("id") == provider:
                lim = p["models"][model].get("limit") or {}
                break
        else:
            return None
        if not num(lim.get("context")):
            return None
        out = min(num(lim.get("output")) or OPENCODE_OUTPUT_MAX, OPENCODE_OUTPUT_MAX)
        if num(lim.get("input")):
            kept = cfg.get("reserved") if num(cfg.get("reserved")) else min(OPENCODE_RESERVED, out)
            return max(0, num(lim["input"]) - kept) or None
        return max(0, num(lim["context"]) - out) or None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def first_request(messages, since, point):
    """The first request's own size when it and the latest one are past POINT, else None. The user's text before it is
    taken off (4 characters a token): a long pasted prompt goes away with the first compaction, the fixed part (system
    prompt, tools, skills) does not."""
    typed, first, latest = 0, None, None
    for m in messages:
        info = m.get("info") if isinstance(m, dict) else None
        if not isinstance(info, dict):
            continue
        if info.get("role") == "user" and first is None:
            typed += sum(len(p.get("text") or "") for p in m.get("parts") or [] if isinstance(p, dict))
        clock = info.get("time") if isinstance(info.get("time"), dict) else {}
        if info.get("role") == "assistant" and info.get("summary") is not True and clock.get("completed"):
            used = opencode_used(info)
            if used:
                first = used if first is None else first
                latest = (used, epoch(clock.get("created")))
    if not point or latest is None or latest[1] < since or latest[0] < point or first - typed // 4 < point:
        return None
    return first


def oc_session(lane):
    if "session" not in lane:
        try:
            lane["session"] = http(lane["port"], "/session/%s" % lane["session_id"])
        except UNREAD as e:  # a server that hangs is waited for once a tick, not by each check
            lane["session"] = e
    if isinstance(lane["session"], Exception):
        raise lane["session"]
    return lane["session"]


def oc_messages(lane):
    """The session's messages, read once a tick. None: a v2 session that is gone."""
    if "messages" not in lane:
        if lane.get("opencodeApi") == "v2":
            import fleet_opencode
            there = fleet_opencode.get_session(lane["name"], lane["port"], lane["session_id"], 3)
            lane["messages"] = (fleet_opencode.messages(lane) or []) if there else None
        else:
            lane["messages"] = http(lane["port"], "/session/%s/message" % lane["session_id"], timeout=15)
    return lane["messages"]


def stop_opencode(lane, directories):
    """(stopped, what happened) after `/goal halt` and an abort of the open turn."""
    import fleet_oc_goal_state
    port, sid = lane["port"], lane["session_id"]

    def state():
        for d in directories:
            s = fleet_oc_goal_state.file_state(d, sid)
            if s:
                return s
        return None

    def halt():  # answers only once the plugin's turn ends, so nobody waits for it
        try:
            http(port, "/session/%s/command" % sid, {"command": "goal", "arguments": "halt"}, timeout=60)
        except (OSError, ValueError):
            pass

    was = state()
    if was == "active":
        threading.Thread(target=halt, daemon=True).start()
        end = time.time() + float(os.environ.get("FLEET_HALT_WAIT") or 15)
        while state() == "active" and time.time() < end:
            time.sleep(0.1)
    halted = state() != "active"
    try:
        http(port, "/session/%s/abort" % sid, {}, timeout=10)
        aborted = True
    except (OSError, ValueError):
        aborted = False
    if not halted:
        return False, "goal loop NOT stopped: /goal halt had no effect%s" % (", its open turn was aborted" if aborted else "")
    if not aborted:
        return False, "NOT stopped: its open turn could not be aborted"
    return True, "goal loop stopped" if was == "active" else "open turn stopped, no goal was active"


# ---- one lane

DESKS = (("ROUTE", "FLEET_ROUTE"), ("DECIDE", "FLEET_DECIDE"))


def tokens(n):
    return "{:,}".format(int(n))


def read_json(path):
    try:
        with open(path) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def count_markers(path, marker, was):
    """Compactions in a transcript, read from where the last look ended. {size, marks}"""
    size = os.path.getsize(path)
    at, marks = (was.get("size") or 0, was.get("marks") or 0) if (was.get("size") or 0) <= size else (0, 0)
    with open(path, "rb") as fh:
        fh.seek(at)
        for line in fh:
            if not line.endswith(b"\n"):
                break
            at += len(line)
            marks += marker in line
    return {"size": at, "marks": marks}


def not_ours(lane, events):
    """EVENTS without the compactions `fleet idle-compact` asked for (issue #1062): those say nothing about a loop."""
    import fleet_mesh as m
    d = read_json(os.path.join(m.state_dir(), "idle-compact", m._check_name(lane["name"]) + ".json"))
    ran = d.get("compacts") or [] if d.get("session_id") == lane["session_id"] else []
    return (e for e in events if e[0] != "compact" or not any(a <= e[1] <= b for a, b in ran))


def look(lane, st, limit):
    """What the lane's transcript says now: {streak, context, point, window, first, dirs}, or None for nothing new."""
    cli, since, told = lane["cli"], lane["since"], bool(st.get("episode"))
    if cli != "opencode":
        path = lane.get("file")
        if not path:
            return None
        was = st.get("seen") or {}
        now = count_markers(path, MARKERS[cli], was)
        st["seen"] = now
        if now["marks"] < limit or (now["marks"] == was.get("marks") and not told and not st.get("retry")):
            return None  # the streak only grows with a compaction, so a transcript with no new one is not read again
        return measure(not_ours(lane, FILE_EVENTS[cli](path)), since)
    if lane.get("opencodeApi") == "v2":
        return None if oc_messages(lane) is None else measure(not_ours(lane, opencode_events(oc_messages(lane))), since)
    s = oc_session(lane)
    stamp = (s.get("time") or {}).get("updated")
    if stamp and stamp == st.get("updated") and not st.get("retry") and not told:
        return None
    st["updated"] = stamp
    messages = oc_messages(lane)
    got = measure(not_ours(lane, opencode_events(messages)), since)
    last = next((m["info"] for m in reversed(messages) if (m.get("info") or {}).get("role") == "assistant"), {})
    got["point"] = compaction_point(lane["port"], last.get("providerID"), last.get("modelID"))
    got["first"] = first_request(messages, since, got["point"])
    got["dirs"] = [d for d in (s.get("directory"), lane.get("dir")) if d]
    return got


def due(ep, limit):
    """The streak at which the lane trips: LIMIT, and past an episode it was already told about, later."""
    if not ep:
        return limit
    return ep["streak"] + limit if ep.get("stopped") else max(limit, 2 * ep["streak"])


def describe(name, ep):
    size = "context %s tokens" % tokens(ep["context"]) if ep.get("context") else "context size unknown"
    if ep.get("point"):
        size += ", OpenCode compacts at %s" % tokens(ep["point"])
    elif ep.get("window"):
        size += " of a %s window" % tokens(ep["window"])
    else:
        size += ", limit unknown"
    if ep.get("first"):
        why = "its first request is %s tokens and OpenCode compacts at %s, so every step compacts" % (
            tokens(ep["first"]), tokens(ep["point"]))
        fix = "load less (MCP tools, skills) or give the model a bigger window before it starts again"
    else:
        why = "%d compactions in a row with no progress (%s)" % (ep["streak"], size)
        fix = "look at it before it starts again" if ep["stopped"] else "stop it or give it a new direction"
    return "COMPACT-LOOP %s: %s; %s, lane marked stalled. Next: %s (issue #975)" % (name, why, ep["how"], fix)


def set_stalled(lane, value):
    """Write the roster row's mark, only while the row is still this launch of this session."""
    import fleet_roster

    def apply(r):
        row = r.get(lane["name"])
        if isinstance(row, dict) and row.get("session_id") == lane["session_id"] and row.get("status") == "live":
            row["stalled"] = value
        return r
    fleet_roster.update(apply)


def check(lane, st, limit):
    """One look at one lane; returns its WARN line or None. ST is its state file's content, changed in place."""
    name, ep = lane["name"], st.get("episode")
    got = look(lane, st, limit)
    if got is None:
        if not ep and lane.get("stalled"):
            set_stalled(lane, None)  # left from before a reopen
        return describe(name, ep) if ep else None
    loop, first = got["streak"] >= due(ep, limit), got.get("first")
    if loop or (first and not ep):
        stopped, how = (False, "NOT stopped (the kit can't halt a %s goal loop from outside)" % lane["cli"])
        st["retry"] = True  # a check that dies between here and the last line is done again
        if lane["cli"] == "opencode" and lane.get("opencodeApi") != "v2":
            stopped, how = stop_opencode(lane, got["dirs"])
        ep = st["episode"] = {"at": time.time(), "streak": got["streak"], "context": got.get("context"),
                              "point": got.get("point"), "window": got.get("window"),
                              "first": None if loop else first, "stopped": stopped, "how": how, "told": []}
        set_stalled(lane, {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ep["at"])),
                           "why": describe(name, ep).split(": ", 1)[1].split("; ")[0], "compactions": ep["streak"],
                           "context": ep["first"] or ep["context"], "limit": ep["point"] or ep["window"],
                           "stopped": stopped})
    elif ep and not got["streak"] and not first:
        st.pop("episode")
        st.pop("retry", None)
        set_stalled(lane, None)
        return None
    elif not ep:
        st.pop("retry", None)
        if lane.get("stalled"):
            set_stalled(lane, None)
        return None
    return describe(name, ep)


def repeats(lane, st, limit):
    """Issue #982: the lane's latest calls are the same one again and again; its WARN line or None."""
    if lane["cli"] == "opencode":
        if lane.get("opencodeApi") != "v2":
            stamp = (oc_session(lane).get("time") or {}).get("updated")
            if stamp and stamp == st.get("repeatUpdated"):
                return None
            st["repeatUpdated"] = stamp
            import fleet_oc_goal_state
            dirs = [d for d in (oc_session(lane).get("directory"), lane.get("dir")) if d]
            if any(fleet_oc_goal_state.file_state(d, lane["session_id"]) in ("stopped", "achieved") for d in dirs):
                return None
        events = opencode_events(oc_messages(lane) or [])
    else:
        path = lane.get("file")
        size = os.path.getsize(path) if path else 0
        if not size or size == st.get("repeatSize"):
            return None
        st["repeatSize"] = size
        events = FILE_EVENTS[lane["cli"]](path, max(0, size - TAIL_BYTES))
    call, n, first = repeated(events, lane["since"])
    if n < limit or call.waits or not first or time.time() - call.at > REPEAT_FRESH \
            or (lane.get("dir") and changed_since(lane["dir"], first)):
        return None
    rep = st.get("repeat")
    if not rep or rep["key"] != call.key:
        st["repeat"] = rep = {"key": call.key, "at": time.time(), "told": []}
        rep["line"] = "REPEAT-LOOP %s: the same %s call %d times in a row with the same result, since %s, and no file " \
            "change seen in its directory; NOT stopped, report only. Next: look at it, then give it a new direction or " \
            "stop it (issue #982)" % (lane["name"], call.tool, n, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(first)))
    return rep["line"]


def tell(name, st, save):
    """One line each to ROUTE and DECIDE per episode. A desk that is down keeps the line in its inbox."""
    import fleet_mesh as m
    rep = st.get("repeat")
    for desk, env in DESKS if rep else ():
        if desk not in rep["told"]:
            m.deliver("fleet", os.environ.get(env) or desk, rep["line"], reopen=False,
                      message_key="repeat-loop-%s-%d" % (name, int(rep["at"])))
            rep["told"].append(desk)
            save()
    ep = st.get("episode")
    if not ep:
        return
    for desk, env in DESKS:
        if desk in ep["told"]:
            continue
        m.deliver("fleet", os.environ.get(env) or desk, describe(name, ep), reopen=False,
                  message_key="compact-loop-%s-%d" % (name, int(ep["at"])))
        ep["told"].append(desk)
        save()
    st.pop("retry", None)


def tick(lanes):
    import fleet_mesh as m
    import fleet_roles
    limit, again = fleet_roles.compact_loop_limit(), fleet_roles.compact_loop_limit(key="repeats")
    root = os.path.join(m.state_dir(), "compact-loop")
    if not (limit or again):  # both checks are off, and one of the lane's tools (issue #1163) is not
        lanes = [x for x in lanes if (x.get("tools") or {}).get("out")]
    if not lanes:
        return
    import fleet_tools_watch
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, ".lock"), "a") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)  # fleet tick and the 2-minute job: one at a time
        except OSError:
            return
        for lane in lanes:
            path = os.path.join(root, m._check_name(lane["name"]) + ".json")
            st, ident = read_json(path), "%s %s" % (lane["session_id"], int(lane["since"]))
            if st.get("ident") != ident:
                st = {"ident": ident}

            def save():
                m._atomic_write(path, json.dumps(st) + "\n")
            try:
                for line in fleet_tools_watch.missing(lane, st, save):
                    print("WARN " + line, flush=True)
            except Exception as e:  # the checks below stand on their own
                m.log("tools-watch %s: %s: %s" % (lane["name"], type(e).__name__, e))
            try:
                line = check(lane, st, limit) if limit else None
                save()
                if again and not st.get("episode"):  # a lane already told about gets no second line
                    line = line or repeats(lane, st, again)
                    save()
                tell(lane["name"], st, save)
                save()
                if line:
                    print("WARN " + line, flush=True)
            except Exception as e:  # one lane's odd transcript never stops the others, or the tick
                m.log("compact-loop %s: %s: %s" % (lane["name"], type(e).__name__, e))


if __name__ == "__main__":
    if sys.argv[1:] != ["tick"]:
        sys.exit("usage: fleet_compact_loop.py tick < lanes.json")
    tick(json.load(sys.stdin))
