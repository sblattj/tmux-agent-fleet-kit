#!/usr/bin/env python3
"""A stand-in Claude Code for test_desk_trim_vm_guest.py: takes --session-id and a first prompt, keeps a session file like
the real one, and answers each typed line. What it does depends on words in the line:

  RUN: <command>   a Bash tool call: runs it, logs the call and its output
  SKILL: <name>    a Skill tool call
  SLOW             never ends its turn
  APIERROR         answers with an API error row
  /compact         a compact_boundary row; the next request is smaller
  anything else    a plain answer
"""
import datetime
import json
import os
import re
import subprocess
import sys
import termios
import time

args = sys.argv[1:]
if "--version" in args:
    print("2.1.353 (Claude Code)")
    sys.exit(0)
sid = args[args.index("--session-id") + 1] if "--session-id" in args else "none"
path = os.path.join(os.path.expanduser("~"), ".claude/projects/work", sid + ".jsonl")
os.makedirs(os.path.dirname(path), exist_ok=True)
n = 0
size = 1000


def put(**row):
    row["timestamp"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    with open(path, "a") as f:
        f.write(json.dumps(row) + "\n")


def say(content, stop="end_turn", **kw):
    global n
    n += 1
    use = {"input_tokens": 10, "cache_creation_input_tokens": size, "cache_read_input_tokens": 0, "output_tokens": 5}
    for _ in range(2):  # the real file has one row per content block, all with the message's usage
        put(type="assistant", message={"id": "m%d" % n, "role": "assistant", "content": content, "usage": use,
                                       "stop_reason": stop}, **kw)


def tool(name, inp, run):
    tid = "t%d" % n
    with open(path, "a") as f:  # Claude Code also keeps copies of its requests: no time, and sometimes before the real row
        f.write(json.dumps({"type": "api-request-blob", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": tid, "name": name, "input": inp}]}}) + "\n")
    say([{"type": "tool_use", "id": tid, "name": name, "input": inp}], "tool_use")
    out, bad = run()
    put(type="user", message={"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tid, "content": out, "is_error": bad}]})


def bash(cmd):
    p = subprocess.run(cmd, shell=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       text=True)
    return p.stdout, p.returncode != 0


def turn(line):
    global size
    if line.strip() == "/compact":
        size = 400
        put(type="system", subtype="compact_boundary", compactMetadata={"trigger": "manual"})
        return
    put(type="user", message={"role": "user", "content": line})
    if "APIERROR" in line:
        say([{"type": "text", "text": "API Error"}], isApiErrorMessage=True)
        return
    if "SLOW" in line:
        return
    m = re.search(r"RUN: (.*)", line)
    if m:
        tool("Bash", {"command": m.group(1)}, lambda: bash(m.group(1)))
    m = re.search(r"SKILL: (\S+)", line)
    if m:
        tool("Skill", {"skill": m.group(1)}, lambda: ("ok", False))
    say([{"type": "text", "text": "done"}])


def prompt():
    rule = "\u2500" * (os.get_terminal_size(1).columns - 1)
    sys.stdout.write("\x1b[2J\x1b[H" + rule + "\r\n\u276f \r\n" + rule + "\r\n  ? for shortcuts\x1b[2;3H")
    sys.stdout.flush()


mode = termios.tcgetattr(0)
mode[3] &= ~(termios.ECHO | termios.ICANON)
termios.tcsetattr(0, termios.TCSANOW, mode)
turn("first prompt")
prompt()
sys.stdout.write("\x1b[?2004h")
sys.stdout.flush()
buf = ""
while True:
    data = os.read(0, 65536).decode("utf-8", "replace")
    if not data:
        time.sleep(0.05)
        continue
    buf += data.replace("\x1b[200~", "").replace("\x1b[201~", "")
    while re.search(r"[\r\n]", buf):
        line, buf = re.split(r"[\r\n]", buf, maxsplit=1)
        if line.strip():
            prompt()  # the real one empties its box at once, not when the turn is over
            turn(line)
    prompt()
    if buf:
        sys.stdout.write(buf)
        sys.stdout.flush()
