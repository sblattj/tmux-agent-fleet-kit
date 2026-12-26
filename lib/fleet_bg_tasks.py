#!/usr/bin/env python3
"""fleet_bg_tasks: the background tasks a Claude session still had running, read from its transcript (issue #246).

`fleet desks restart` stops a desk's pane and resumes its session in a new one. A standing background task (a Monitor,
or a background shell) dies with the old pane, and Claude's sessions/<pid>.json only says `status: shell` (idle with a
background task): it never names the task. The transcript does:

  - the start: an assistant record's `tool_use` named Monitor, or Bash, with its exact input;
  - the task id: the matching `tool_result` says "Monitor started (task X" or "running in background with ID: X", or its
    record's `toolUseResult` has `backgroundTaskId`. Only that field counts for a Bash call without `run_in_background:
    true` (#1096: Claude moved the command to the background itself), since its text is whatever the command printed;
  - the end: a `<task-notification>` block (in a user or queue-operation record; one block can name several
    `<task-id>`s) with `<status>completed|failed|killed|stopped</status>` or a `[Monitor expired after` event, or a
    TaskStop / KillShell / KillBash call naming the task. Some ends leave no marker (a stop from the UI, a Monitor
    timeout), so a Monitor whose `timeout_ms` has passed counts as ended too (no `timeout_ms`: no guess).

A task started before --since (the current pane's launch time: anything older died with an earlier pane) never counts.

  fleet_bg_tasks.py live --transcript F [--since ISO] [--now EPOCH]   JSON list of still-running tasks, oldest first
  fleet_bg_tasks.py names --transcript F [--since ISO] [--shells]     the same as one line, `Bash DESCRIPTION; ...`, empty
                                                                      when none, those of its subagents too; --shells leaves the Monitors out,
                                                                      --moved leaves only the commands Claude moved to
                                                                      the background that are inside their own timeout
  fleet_bg_tasks.py prompt --spec F --desk D                          the resume prompt that re-arms them

Each task: {tool: Monitor|Bash, task_id, started, description, command, input, name}, and sub: true when a subagent started it. `name` is the description, and with
none the program and the task id: a command's text can hold a secret. Identical inputs are listed once (--moved looks at each).
A transcript line that is not JSON is skipped. Exit 0 with [] when nothing is running; 2 on a usage error.
"""
import argparse
import datetime as dt
import glob
import json
import os
import re
import sys
import time
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

TERMINAL = re.compile(r"<status>(completed|failed|killed|stopped)</status>")
EXPIRED = "[Monitor expired after"
BLOCK = re.compile(r"<task-notification>(.*?)(?:</task-notification>|$)", re.S)
TASK_ID = re.compile(r"<task-id>([^<]+)</task-id>")
STARTED = re.compile(r"Monitor started \(task ([A-Za-z0-9_-]+)|running in background with ID: ([A-Za-z0-9_-]+)")
BASH_TIMEOUT_MS = 120000  # Claude Code's timeout for a Bash call that names none
STOP_TOOLS = ("TaskStop", "KillShell", "KillBash")
OUT_END = re.compile(rb"\[(?:killed|exited with code -?\d+)\]\s*\Z")  # how Claude Code ends an output file
GONE = re.compile(r"is not running|no task found", re.I)  # why a stop was refused when the task had ended already


def epoch(ts):
    """ISO 8601 (Z or offset, with or without fractions) -> seconds, or None."""
    if not ts:
        return None
    try:
        return dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def strings(o):
    """Every string inside a decoded JSON value."""
    if isinstance(o, str):
        yield o
    elif isinstance(o, dict):
        for v in o.values():
            yield from strings(v)
    elif isinstance(o, list):
        for v in o:
            yield from strings(v)


def result_text(c):
    return "\n".join(strings(c)) if not isinstance(c, str) else c


def subagents(path):
    """The transcripts of the subagents of the session whose transcript is path. Their commands end with the session too."""
    return sorted(glob.glob(os.path.join(glob.escape(path[:-len(".jsonl")]), "subagents", "**", "*.jsonl"), recursive=True))


def out_ended(path):
    """True when a command's output file says how the command ended."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - 100))
            return bool(OUT_END.search(f.read()))
    except (OSError, ValueError, TypeError):
        return False


def records(paths):
    """(path, record) for each JSON object line."""
    for p in paths:
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(e, dict):
                    yield p, e


def live(path, since=None, now=None, repeats=False, also=()):
    """The tasks of the transcript path, and of the transcripts in also, that still run."""
    now = time.time() if now is None else now
    starts = {}   # tool_use id -> start record
    ended = set()
    stops = {}    # tool_use id -> the task a TaskStop named
    for src, e in records([path, *also]):
        msg = e.get("message") if isinstance(e.get("message"), dict) else {}
        content = msg.get("content")
        # only the session's own records: an api-request-blob replays the same content with no timestamp
        if isinstance(content, list) and e.get("type") in ("assistant", "user"):
            for c in content:
                if not isinstance(c, dict) or not isinstance(c.get("id") or c.get("tool_use_id"), str):
                    continue
                if c.get("type") == "tool_use" and e.get("type") == "assistant":
                    inp = c.get("input") if isinstance(c.get("input"), dict) else {}
                    name = c.get("name")
                    if name in ("Monitor", "Bash"):
                        starts[c.get("id")] = {"tool": name, "started": e.get("timestamp"), "input": inp, "sub": src != path and "/subagents/" in src}
                    elif name in STOP_TOOLS:
                        t = inp.get("task_id") or inp.get("shell_id") or inp.get("bash_id")
                        if isinstance(t, str):
                            stops[c["id"]] = t
                elif c.get("type") == "tool_result" and c.get("tool_use_id") in stops:
                    if c.get("is_error") and not GONE.search(result_text(c.get("content"))):  # refused: it ended nothing
                        del stops[c["tool_use_id"]]
                elif c.get("type") == "tool_result" and e.get("type") == "user" and c.get("tool_use_id") in starts and not c.get("is_error"):
                    rec, res = starts[c.get("tool_use_id")], e.get("toolUseResult")
                    tid = res.get("backgroundTaskId") if isinstance(res, dict) else None
                    if not tid and (rec["tool"] == "Monitor" or rec["input"].get("run_in_background") is True):
                        m = STARTED.search(result_text(c.get("content")))
                        tid = (m.group(1) or m.group(2)) if m else None
                    if isinstance(tid, str) and tid:
                        rec["task_id"] = tid
                        rec["out"] = res.get("backgroundOutputPath") if isinstance(res, dict) else None
                    else:
                        del starts[c.get("tool_use_id")]
        for s in strings(e):
            if "<task-notification>" not in s:
                continue
            for b in BLOCK.findall(s):
                if TERMINAL.search(b) or EXPIRED in b:
                    ended.update(t.strip() for t in TASK_ID.findall(b))
    ended.update(stops.values())
    t0 = epoch(since)
    out, seen = [], set()
    for rec in starts.values():
        tid = rec.get("task_id")
        if not tid or tid in ended:
            continue
        # Claude stops a finished subagent's command and writes that nowhere but in its output file. The session's own
        # commands always get a notification, and their output could end in the same words while they still run
        if rec["sub"] and rec.get("out") and out_ended(rec["out"]):
            continue
        st = epoch(rec["started"])
        if t0 is not None and (st is None or st < t0):
            continue
        inp = rec["input"]
        tm = inp.get("timeout_ms")
        if rec["tool"] == "Monitor" and not inp.get("persistent") and isinstance(tm, (int, float)) and st is not None \
                and st + tm / 1000.0 <= now:
            continue
        key = json.dumps([rec["tool"], inp.get("command")], sort_keys=True)
        if key in seen and not repeats:
            continue
        seen.add(key)
        out.append({"tool": rec["tool"], "task_id": tid, "started": rec["started"],
                    "description": inp.get("description", ""), "command": inp.get("command", ""), "input": inp, "name": label(inp, tid),
                    **({"sub": True} if rec["sub"] else {})})  # a subagent started it
    out.sort(key=lambda r: epoch(r["started"]) or 0)
    return out


def label(inp, tid):
    """What to call a task: its description, else its program and task id. Never its command, which can hold a secret."""
    text = str(inp.get("description") or "")
    if not text.strip():
        first = (str(inp.get("command") or "").split() or [""])[0]
        text = "%s(task %s)" % (first + " " if re.fullmatch(r"(?:[\w./-]*/)?[\w.-]{1,24}", first) else "", tid)
    return one_line(text)


def one_line(text):
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())[:80]


def plain(t):
    """What to call a task where not one word of its command may show: its description, else its task id."""
    return one_line(str((t.get("input") or {}).get("description") or "")) or "no description, task %s" % t.get("task_id")


def names(tasks):
    return "; ".join(dict.fromkeys("%s %s" % (t["tool"], t["name"]) for t in tasks))


def moved(tasks, now=None):
    """The commands Claude moved to the background that are still inside their own timeout: the time they would have held
    the turn for without the move."""
    now = time.time() if now is None else now
    out = []
    for t in tasks:
        ms, st = t["input"].get("timeout"), epoch(t["started"])
        if t["tool"] == "Bash" and t["input"].get("run_in_background") is not True and st is not None \
                and now < st + (ms if isinstance(ms, (int, float)) else BASH_TIMEOUT_MS) / 1000.0:
            out.append(t)
    return out


def prompt(tasks, desk):
    mons = [t for t in tasks if t["tool"] == "Monitor"]
    shells = [t for t in tasks if t["tool"] != "Monitor"]
    if not tasks:
        return ""
    lines = ["[fleet] desk restart of %s (fleet desks restart, issue #246): your session was resumed in a new pane, and"
             " the background tasks below were running in the old pane and stopped with it." % desk]
    if mons:
        lines.append("First, before anything else, re-arm each standing Monitor with exactly this input (one Monitor call"
                     " per line, the JSON after the word Monitor is its input; skip one only if it is already running"
                     " again):")
        lines += ["Monitor " + json.dumps(t["input"], ensure_ascii=False, sort_keys=True) for t in mons]
    if shells:
        lines.append("These background shells were running too. Re-run one only if it is a standing watch, never a"
                     " one-shot such as a push or a deploy:")
        lines += ["Bash " + json.dumps(t["input"], ensure_ascii=False, sort_keys=True) for t in shells]
    lines.append("Then carry on with your role.")
    return "\n".join(lines) + "\n"


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet_bg_tasks.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("live")
    a.add_argument("--transcript", required=True)
    a.add_argument("--since")
    a.add_argument("--now", type=float)
    n = sub.add_parser("names")
    n.add_argument("--transcript", required=True, action="append")  # more than one: a lane whose session changed
    n.add_argument("--since")
    n.add_argument("--shells", action="store_true")
    n.add_argument("--moved", action="store_true")
    n.add_argument("--now", type=float)
    b = sub.add_parser("prompt")
    b.add_argument("--spec", required=True)
    b.add_argument("--desk", required=True)
    o = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # half a character in a task's input prints as ?
    if o.cmd == "live":
        # a subagent's Monitor is not the session's to re-arm
        tasks = live(o.transcript, o.since, o.now)
        mine = {t["task_id"] for t in tasks}
        tasks += [t for t in live(o.transcript, o.since, o.now, also=subagents(o.transcript))
                  if t["tool"] == "Bash" and t["task_id"] not in mine]
        json.dump(tasks, sys.stdout, ensure_ascii=False, indent=1)
        sys.stdout.write("\n")
    elif o.cmd == "names":
        also = o.transcript[1:] + [s for p in o.transcript for s in subagents(p)]
        tasks = [t for t in live(o.transcript[0], o.since, o.now, repeats=o.moved, also=also) if t["tool"] != "Monitor" or not o.shells]
        print(names(moved(tasks, o.now) if o.moved else tasks))
    else:
        with open(o.spec, encoding="utf-8") as f:
            spec = json.load(f)
        sys.stdout.write(prompt(spec.get("tasks", spec) if isinstance(spec, dict) else spec, o.desk))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
