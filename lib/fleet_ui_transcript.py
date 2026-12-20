#!/usr/bin/env python3
"""GET /api/v1/lanes/<name>/transcript (docs/ui/api-v1.md "Transcript", refs #124). Owner: build lane api-transcript.

Turns a lane's Claude Code transcript (<projects>/*/<sessionId>.jsonl) into chat messages: one message per content
block of each main-chain user or assistant record, tool results folded into their tool_use (or sent as patches when
the tool_use was on an earlier page). The cursor is "<sessionId>:<byte offset just past the last whole line read>",
so a poll with after=<cursor> reads only the lines appended since.

Python 3.9+ stdlib only. Reads state only through ctx (ctx.state, ctx.projects): never the live fleet in tests.
"""
import glob
import json
import os
import re
import time

from fleet_ui_api import ApiError

STUBS = ()

TEXT_CAP = 16 * 1024       # bytes, every text and tool result
INPUT_CAP = 2 * 1024       # bytes, each string inside tool.input
SUMMARY_CAP = 200          # characters, tool.summary
FALLBACK_TTL = 10.0        # seconds a name -> file fallback lookup is cached (the client polls every second)

# User text that a person did not type: the fleet mesh's typed pointers, hook output, system reminders, slash-command
# echoes. These render as notices, not as the human's words.
NOTICE_PREFIXES = ("[fleet]", "<system-reminder>", "<command-name>", "<command-message>", "<command-args>",
                   "<local-command-stdout>", "<local-command-stderr>", "<local-command-caveat>",
                   "<user-prompt-submit-hook>", "<task-notification>", "<bash-stdout>", "<bash-stderr>",
                   "Caveat: The messages below", "[Request interrupted", "PreToolUse:", "PostToolUse:",
                   "Stop hook", "SessionStart:")

# The same, in a record the CLI marks as typed by a person (origin.kind "human"): only the mesh's pointer, which goes in
# through the keyboard, and a slash command's echo. Anything else in such a record is the person's own text, tags too.
TYPED_NOTICE = re.compile(r"\s*(?:\[fleet\]|<command-(?:name|message)>[^<]*</command-(?:name|message)>)")
BASH_INPUT = re.compile(r"\s*<bash-input>(.*)</bash-input>\s*", re.S)

# The input key that best names what a tool call does, in order of preference.
SUMMARY_KEYS = ("file_path", "notebook_path", "path", "command", "pattern", "url", "query", "description", "prompt",
                "skill", "subject")

_fallback_cache = {}


# ---------------------------------------------------------------- caps

def cap(s, limit=TEXT_CAP):
    """(s cut to `limit` UTF-8 bytes on a character boundary, whether it was cut)."""
    if not isinstance(s, str):
        s = "" if s is None else str(s)
    b = s.encode("utf-8")
    if len(b) <= limit:
        return s, False
    return b[:limit].decode("utf-8", "ignore"), True


def cap_input(v, flag):
    """tool.input with every string value capped at INPUT_CAP bytes, recursively. flag[0] turns True on a cut."""
    if isinstance(v, str):
        out, cut = cap(v, INPUT_CAP)
        if cut:
            flag[0] = True
        return out
    if isinstance(v, dict):
        return {k: cap_input(x, flag) for k, x in v.items()}
    if isinstance(v, list):
        return [cap_input(x, flag) for x in v]
    return v


# ---------------------------------------------------------------- finding the file

def _roster(ctx):
    try:
        with open(ctx.path("roster.json"), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _names_in(path, name):
    """True when the file has an agent-name or custom-title record equal to `name`."""
    needle = json.dumps(name).encode("utf-8")
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return False
    if needle not in data:
        return False
    for ln in data.splitlines():
        if needle not in ln or (b'"agent-name"' not in ln and b'"custom-title"' not in ln):
            continue
        try:
            rec = json.loads(ln.decode("utf-8", "replace"))
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("type") == "agent-name" and rec.get("agentName") == name:
            return True
        if rec.get("type") == "custom-title" and rec.get("customTitle") == name:
            return True
    return False


def _by_name(ctx, name):
    """The newest .jsonl in any project dir that names the lane (agent-name or custom-title), or None. Cached briefly:
    this scans every transcript, and the client polls once a second."""
    key = (ctx.projects, name)
    hit = _fallback_cache.get(key)
    if hit and time.time() - hit[1] < FALLBACK_TTL and (hit[0] is None or os.path.exists(hit[0])):
        return hit[0]
    files = []
    for p in glob.glob(os.path.join(glob.escape(ctx.projects), "*", "*.jsonl")):
        try:
            files.append((os.path.getmtime(p), p))
        except OSError:
            continue
    found = None
    for _, p in sorted(files, reverse=True):
        if _names_in(p, name):
            found = p
            break
    _fallback_cache[key] = (found, time.time())
    return found


def find_source(ctx, name, session_id):
    """(path, sessionId) of the lane's Claude transcript, or (None, session_id). Globs on the session id (never derives
    the project slug from dir), then falls back to the newest file that names the lane."""
    if session_id:
        hits = glob.glob(os.path.join(glob.escape(ctx.projects), "*", glob.escape(session_id) + ".jsonl"))
        if hits:
            return max(hits, key=lambda p: os.path.getmtime(p)), session_id
    p = _by_name(ctx, name)
    if p:
        return p, os.path.basename(p)[:-len(".jsonl")]
    return None, session_id


# ---------------------------------------------------------------- reading lines

def read_lines(path, start):
    """[(end offset, raw line bytes)] for every whole line from byte `start`, and the size of the file. A trailing
    line with no newline yet (a writer mid-append) is left for the next read."""
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(start)
        data = f.read(max(0, size - start))
    out = []
    pos = 0
    while True:
        nl = data.find(b"\n", pos)
        if nl < 0:
            break
        out.append((start + nl + 1, data[pos:nl]))
        pos = nl + 1
    return out, size


def _at_line_start(path, offset):
    if offset == 0:
        return True
    try:
        with open(path, "rb") as f:
            f.seek(offset - 1)
            return f.read(1) == b"\n"
    except OSError:
        return False


# ---------------------------------------------------------------- records -> messages

def _rel(path, cwd):
    if not isinstance(path, str):
        return path
    if cwd and path.startswith(cwd.rstrip("/") + "/"):
        return path[len(cwd.rstrip("/")) + 1:]
    home = os.path.expanduser("~")
    if home and home != "/" and (path == home or path.startswith(home + "/")):
        return "~" + path[len(home):]
    return path


def summary(name, inp, cwd=None):
    """One line naming what the tool call does: the file path, the command, the pattern or the description."""
    if not isinstance(inp, dict):
        return name or ""
    for k in SUMMARY_KEYS:
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            if k in ("file_path", "notebook_path", "path"):
                v = _rel(v, cwd)
            line = v.strip().splitlines()[0]
            return line[:SUMMARY_CAP]
    return name or ""


def diffs(name, inp):
    """Edit -> one diff, MultiEdit -> one per edit, Write -> old null. Each side capped at TEXT_CAP.
    (diffs, cut)."""
    if not isinstance(inp, dict):
        return [], False
    path = inp.get("file_path")
    raw = []
    if name == "Edit":
        raw = [(inp.get("old_string"), inp.get("new_string"))]
    elif name == "MultiEdit":
        raw = [(e.get("old_string"), e.get("new_string")) for e in inp.get("edits") or [] if isinstance(e, dict)]
    elif name == "Write":
        raw = [(None, inp.get("content"))]
    out, cut = [], False
    for old, new in raw:
        d = {"path": path, "old": None, "new": None}
        if old is not None:
            d["old"], c1 = cap(old)
            cut = cut or c1
        if new is not None:
            d["new"], c2 = cap(new)
            cut = cut or c2
        out.append(d)
    return out, cut


def result_text(content):
    """A tool_result's content (a string, or a list of text and image blocks) as one string."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict):
                if b.get("type") == "text":
                    parts.append(b.get("text") or "")
                elif b.get("type") == "image":
                    parts.append("[image]")
            elif isinstance(b, str):
                parts.append(b)
        return "\n".join(parts)
    return "" if content is None else json.dumps(content)


def _typed(rec):
    origin = rec.get("origin")
    return isinstance(origin, dict) and origin.get("kind") == "human"


def is_notice(rec, text):
    if rec.get("isMeta") or rec.get("isCompactSummary"):
        return True
    if _typed(rec):
        return bool(TYPED_NOTICE.match(text))
    return text.lstrip().startswith(NOTICE_PREFIXES)


def user_text(rec, text):
    """A `! command` typed into the CLI is saved inside a <bash-input> tag: give back what the person typed."""
    m = None if _typed(rec) else BASH_INPUT.fullmatch(text)
    return "! " + m.group(1).strip() if m else text


def _text_msg(mid, at, role, kind, text):
    t, cut = cap(text)
    m = {"id": mid, "at": at, "role": role, "kind": kind, "text": t}
    if cut:
        m["truncated"] = True
    return m


def record_messages(rec):
    """(messages, results) from one transcript record. results: [(tool_use_id, status, result, cut)]."""
    rtype = rec.get("type")
    if rtype not in ("user", "assistant") or rec.get("isSidechain"):
        return [], []
    msg = rec.get("message") or {}
    content = msg.get("content")
    uuid = rec.get("uuid") or ""
    at = rec.get("timestamp")
    cwd = rec.get("cwd")
    if isinstance(content, str):
        if not content.strip():
            return [], []
        kind = "notice" if rtype == "user" and is_notice(rec, content) else "text"
        if rtype == "user" and kind == "text":
            content = user_text(rec, content)
        return [_text_msg(uuid, at, rtype, kind, content)], []
    if not isinstance(content, list):
        return [], []
    many = len(content) > 1
    out, results = [], []
    for i, b in enumerate(content):
        if not isinstance(b, dict):
            continue
        bid = "%s:%d" % (uuid, i) if many else uuid
        bt = b.get("type")
        if bt == "text":
            text = b.get("text") or ""
            if not text.strip():
                continue
            kind = "notice" if rtype == "user" and is_notice(rec, text) else "text"
            out.append(_text_msg(bid, at, rtype, kind, text))
        elif bt == "thinking":
            text = b.get("thinking") or ""
            if text.strip():
                out.append(_text_msg(bid, at, rtype, "thinking", text))
        elif bt == "tool_use":
            name = b.get("name") or ""
            raw = b.get("input") if isinstance(b.get("input"), dict) else {}
            flag = [False]
            dl, dcut = diffs(name, raw)
            tool = {"name": name, "summary": summary(name, raw, cwd), "input": cap_input(raw, flag),
                    "status": "running", "result": None, "diffs": dl}
            if flag[0] or dcut:
                tool["truncated"] = True
            out.append({"id": b.get("id") or bid, "at": at, "role": rtype, "kind": "tool", "tool": tool})
        elif bt == "tool_result":
            r, cut = cap(result_text(b.get("content")))
            results.append((b.get("tool_use_id"), "error" if b.get("is_error") else "ok", r, cut))
    return out, results


def parse(lines, limit=None):
    """(messages, patches, end offset) from [(end offset, raw line)]. With `limit`, stops after the record that
    brings the message count to `limit` (paging forward); results for tool_use ids not seen become patches."""
    messages, patches, tools = [], [], {}
    end = None
    for off, raw in lines:
        end = off
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        msgs, results = record_messages(rec)
        for m in msgs:
            messages.append(m)
            if m["kind"] == "tool":
                tools[m["id"]] = m["tool"]
        for tid, status, result, cut in results:
            t = tools.get(tid)
            if t is not None:
                t["status"], t["result"] = status, result
                if cut:
                    t["truncated"] = True
            else:
                p = {"id": tid, "status": status, "result": result}
                if cut:
                    p["truncated"] = True
                patches.append(p)
        if limit is not None and len(messages) >= limit:
            break
    return messages, patches, end


# ---------------------------------------------------------------- endpoint

def _parse_after(after):
    """(sessionId, offset) from a cursor, or (None, None) when it is not one."""
    if not after or ":" not in after:
        return None, None
    sid, _, off = after.rpartition(":")
    try:
        n = int(off)
    except ValueError:
        return None, None
    return (sid, n) if n >= 0 else (None, None)


def transcript(ctx, name, after, limit):
    """(200, {"lane", "sessionId", "source", "cursor", "reset", "messages", "patches"}) per api-v1.md "Transcript"."""
    entry = _roster(ctx).get(name)
    if not isinstance(entry, dict):
        raise ApiError(404, "no_lane", "no lane named %s in the roster" % name)
    path, sid = find_source(ctx, name, entry.get("session_id"))
    if not path:
        return 200, {"lane": name, "sessionId": sid, "source": None, "cursor": None, "reset": bool(after),
                     "messages": [], "patches": []}
    reset = False
    a_sid, a_off = _parse_after(after)
    if after:
        size = os.path.getsize(path)
        if a_sid != sid or a_off is None or a_off > size or not _at_line_start(path, a_off):
            reset = True
    if after and not reset:
        lines, _ = read_lines(path, a_off)
        messages, patches, end = parse(lines, limit)
        cursor_off = end if end is not None else a_off
    else:
        lines, _ = read_lines(path, 0)
        messages, _, end = parse(lines)
        messages, patches = messages[-limit:], []
        cursor_off = end if end is not None else 0
    return 200, {"lane": name, "sessionId": sid, "source": "claude", "cursor": "%s:%d" % (sid, cursor_off),
                 "reset": reset, "messages": messages, "patches": patches}
