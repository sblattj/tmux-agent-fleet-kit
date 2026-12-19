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
manual ones never do. Known limit: a loop whose tool calls keep giving new results is not caught by the count.

On a trip, in this order: an OpenCode v1 lane's goal loop is halted (the goal plugin's own `/goal halt`) and its open
turn aborted; the roster row gets `stalled`; ROUTE and DECIDE get one COMPACT-LOOP line each. Every other CLI (and
OpenCode v2) has no halt the kit can send from outside without typing into a busy pane, so the lane is marked and told
about, and the line says NOT stopped. The mark goes away on progress, or after a reopen. A lane told about once is told
about again only after it was stopped and looped `limit` times more, or at twice the count when it was not stopped.

State: $FLEET_STATE/compact-loop/NAME.json. Prints one `WARN COMPACT-LOOP ...` line per stalled lane.
"""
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

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

OPENCODE_OUTPUT_MAX = 32000   # OpenCode's own cap on the output it reserves
OPENCODE_RESERVED = 20000     # what it keeps free under a model's input limit
MARKERS = {"claude": b'"compact_boundary"', "codex": b'"compacted"', "kiro": b'"summarization"',
           "agy": b"# Resuming from a compaction"}
# what changes between two runs of the same call: Codex and agy write times and ids into every result
NOISE = re.compile(r'(?:chunk[_ ]id|wall[_ ]time(?:_seconds)?|duration_seconds)\W{1,8}[\w.+-]+|'
                   r'(?:Created|Completed) At: [\dT:.+Z-]+', re.I)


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


def call_key(tool, given, result):
    text = NOISE.sub("", json.dumps([tool, given, result], sort_keys=True, default=str))
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


# ---- events, oldest first: ("compact", at), ("call", key) for a finished call, ("context", tokens)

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
            if isinstance(s, dict) and s.get("status") == "completed":
                yield "call", call_key(p.get("tool") or p.get("name"), s.get("input"), s.get("output") or s.get("content"))


def opencode_used(info):
    t = info.get("tokens") if isinstance(info.get("tokens"), dict) else {}
    c = t.get("cache") if isinstance(t.get("cache"), dict) else {}
    return num(t.get("input")) + num(c.get("read")) + num(c.get("write"))


def rows(path):
    with open(path, errors="replace") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict):
                yield r


def claude_events(path):
    calls = {}
    for r in rows(path):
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
            elif b.get("type") == "tool_result" and b.get("is_error") is not True and b.get("tool_use_id") in calls:
                yield "call", call_key(*calls[b["tool_use_id"]], b.get("content"))


def codex_events(path):
    calls = {}
    for r in rows(path):
        p = r.get("payload") if isinstance(r.get("payload"), dict) else {}
        t = p.get("type")
        if r.get("type") == "compacted":
            yield "compact", epoch(r.get("timestamp"))
        elif t in ("function_call", "custom_tool_call"):
            calls[p.get("call_id")] = (p.get("name"), p.get("arguments") or p.get("input"))
        elif t in ("function_call_output", "custom_tool_call_output") and p.get("call_id") in calls:
            yield "call", call_key(*calls[p["call_id"]], p.get("output"))
        elif t == "token_count" and isinstance(p.get("info"), dict):
            last = p["info"].get("last_token_usage")
            if isinstance(last, dict) and num(last.get("input_tokens")):
                yield "context", num(last["input_tokens"])
            if num(p["info"].get("model_context_window")):
                yield "window", num(p["info"]["model_context_window"])


def kiro_events(path):
    calls = {}
    for r in rows(path):
        p = r.get("payload") if isinstance(r.get("payload"), dict) else {}
        if p.get("type") == "tombstone" and p.get("kind") == "summarization":
            yield "compact", epoch(r.get("timestamp"))
        elif p.get("type") == "tool_call":
            calls[p.get("toolCallId")] = (p.get("toolName"), p.get("args"))
        elif p.get("type") == "tool_result" and p.get("success") is not False and p.get("toolCallId") in calls:
            yield "call", call_key(*calls[p["toolCallId"]], p.get("content"))


def agy_events(path):
    waiting = []  # agy has no call ids: results follow their PLANNER_RESPONSE in order
    for r in rows(path):
        content = r.get("content") or ""
        if r.get("type") == "CHECKPOINT":
            if str(content).startswith("# Resuming from a compaction"):
                yield "compact", epoch(r.get("created_at"))
        elif r.get("type") == "PLANNER_RESPONSE":
            waiting = [(c.get("name"), c.get("args")) for c in r.get("tool_calls") or [] if isinstance(c, dict)]
        elif waiting and r.get("type") != "USER_INPUT" and r.get("source") != "SYSTEM":
            call = waiting.pop(0)
            if r.get("status") in (None, "DONE"):
                yield "call", call_key(*call, content)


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
            progress = progress or v not in seen
            seen.add(v)
        elif v >= since:
            streak = 0 if progress else streak + 1
            progress, at_compact = False, used
        else:
            streak, progress = 0, False
    return {"streak": 0 if progress else streak, "context": at_compact or used, "window": window}


# ---- OpenCode v1 over the lane's own port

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
        return measure(FILE_EVENTS[cli](path), since)
    if lane.get("opencodeApi") == "v2":
        import fleet_opencode
        if not fleet_opencode.get_session(lane["name"], lane["port"], lane["session_id"], 3):
            return None
        return measure(opencode_events(fleet_opencode.messages(lane) or []), since)
    s = http(lane["port"], "/session/%s" % lane["session_id"])
    stamp = (s.get("time") or {}).get("updated")
    if stamp and stamp == st.get("updated") and not st.get("retry") and not told:
        return None
    st["updated"] = stamp
    messages = http(lane["port"], "/session/%s/message" % lane["session_id"], timeout=15)
    got = measure(opencode_events(messages), since)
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
    name, ident = lane["name"], "%s %s" % (lane["session_id"], int(lane["since"]))
    if st.get("ident") != ident:
        st.clear()
        st["ident"] = ident
    ep = st.get("episode")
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


def tell(name, st, save):
    """One line each to ROUTE and DECIDE per episode. A desk that is down keeps the line in its inbox."""
    import fleet_mesh as m
    ep = st.get("episode")
    if not ep:
        return
    for desk, env in (("ROUTE", "FLEET_ROUTE"), ("DECIDE", "FLEET_DECIDE")):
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
    limit = fleet_roles.compact_loop_limit()
    root = os.path.join(m.state_dir(), "compact-loop")
    if not limit:
        return
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, ".lock"), "a") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)  # fleet tick and the 2-minute job: one at a time
        except OSError:
            return
        for lane in lanes:
            path = os.path.join(root, m._check_name(lane["name"]) + ".json")
            st = read_json(path)

            def save():
                m._atomic_write(path, json.dumps(st) + "\n")
            try:
                line = check(lane, st, limit)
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
