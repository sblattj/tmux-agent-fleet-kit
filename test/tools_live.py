"""The steps of the live test for asked-for tools (test_tools_live.sh sets everything up and cleans up; issue #1170).

  tools_live.py CLI SCENARIO[,SCENARIO...]

  path      a worker without a tool: blocked, blocked in a helper, asks, does other work and waits, ROUTE's yes, closed and
            opened (OpenCode may do without that), uses it, a helper uses it, and the work it began with goes on in the same session
  control   the same lane, closed and opened the same way without a yes: it never gets the tool
  goon      OpenCode only: a goal lane that ends a turn without waiting still gets the next one from its goal plugin
  waits     Codex and OpenCode: a goal lane waits for an answer, twice: for FLEET_TOOLS_LIVE_QUIET seconds (300) it begins no turn of
            its own, then the answer comes and it goes on in the same session; the second time it is parked and opened by the answer
  loops     the control of `waits`, for a kit without the pause: the same lane begins turns while it waits; stopped after 5
  missing   a worker calls a tool it lacks and doesn't ask: ROUTE hears TOOL-MISSING, once
  callers   a real ROUTE session has to answer --tools; a shell of the test's own tmux, for the human's terminal, has not
  browser   base,browser has cdp-toolkit; only its search_tools is called, with no browser to reach
  probe     a probe started at base asks for the web, gets it and searches; one started at base,web searches and can't write
  desk      a real ROUTE session answers a lane's ask by itself
  compact   what was left out is still known after the CLI compacted the session

A step is judged by the CLI's own session file, by what the toy server wrote down, or by the kit's records; never by what the
model says about it. A model words things differently every time, so a scenario that fails is tried again on a fresh lane, up
to FLEET_TOOLS_LIVE_TRIES times (3). The last lines say for each step how many tries it passed: PASS (all), SOMETIMES, FAIL.
"""
import glob
import json
import os
import re
import shlex
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
T, CLI = os.environ["TOOLS_LIVE_T"], sys.argv[1]
WAIT = int(os.environ.get("FLEET_TOOLS_LIVE_WAIT") or 600)
TRIES = min(3, int(os.environ.get("FLEET_TOOLS_LIVE_TRIES") or 3))
MODEL = os.environ["TOOLS_LIVE_MODEL"]
STATE, SOCK = os.environ["FLEET_STATE"], os.environ["FLEET_TMUX_SOCKET"]
FLEET, GOAL = os.path.join(ROOT, "bin", "fleet"), os.path.join(ROOT, "bin", "fleet-goal")
TOY = "mcp:toysrv"
sys.path.insert(0, os.path.join(ROOT, "lib"))
COUNT = {}  # (scenario, step) -> [passed, tried]
START = time.time()


def say(text):
    print("%s %s" % (time.strftime("%H:%M:%S"), text), flush=True)


def rows(path):
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    out.append(r)
    except OSError:
        pass
    return out


def text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def run(*argv, env=None, timeout=240):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=dict(os.environ, **env or {}))
        return p.returncode, p.stdout + p.stderr
    except subprocess.TimeoutExpired as e:
        return 124, "timed out after %ss: %s" % (timeout, (e.stdout or b"")[-400:])


def row(lane):
    try:
        with open(os.path.join(STATE, "roster.json")) as f:
            return json.load(f).get(lane) or {}
    except (OSError, ValueError):
        return {}


def log_rows(lane):
    return [r for r in rows(os.path.join(STATE, "tools-log.jsonl")) if r.get("lane") == lane]


def inbox(name):
    return [str(r.get("text") or "") for r in rows(os.path.join(STATE, "inbox", name + ".jsonl"))]


def trace(d, event, word=None):
    d = os.path.realpath(d)
    return [r for r in rows(os.path.join(T, "trace.jsonl")) if r["cwd"] == d and r["event"] == event and word in (None, r.get("word"))]


def tick():
    rc, out = run(FLEET, "tick", "--hooks-only", timeout=120)
    if rc:
        say("  tick rc=%s %s" % (rc, out.strip()[-300:]))


def until(what, fn, wait=None, ticks=True):
    """fn's first true answer, or None when the time is up. The kit's timer is this loop: it runs the tick."""
    end, last = time.time() + (wait or WAIT), 0
    while True:
        got = fn()
        if got or time.time() > end:
            break
        if ticks and time.time() - last > 10:
            tick()
            last = time.time()
        time.sleep(2)
    say("  %s %s" % ("seen:" if got else "not seen in time:", what))
    return got


class Lost(Exception):
    pass


class Try:
    """One try of one scenario. The first step that fails ends it: those after it lean on it, so they don't count as tried."""

    def __init__(self, name, n):
        self.name, self.n, self.bad = name, n, False

    def step(self, label, ok, why=""):
        c = COUNT.setdefault((self.name, label), [0, 0])
        c[0] += bool(ok)
        c[1] += 1
        say("%s %s/%s: %s%s" % ("PASS" if ok else "FAIL", self.name, self.n, label, "" if ok else " (%s)" % (str(why).strip()[-600:] or "no")))
        if not ok:
            self.bad = True
            raise Lost(label)


# ---- the panes the test types into: a stand-in for ROUTE, and a shell for the human's terminal ---------------------

def in_pane(who, cmd, wait=90):
    d = os.path.join(T, "run", who)
    if os.path.exists(os.path.join(d, "out")):
        os.remove(os.path.join(d, "out"))
    with open(os.path.join(d, "cmd.new"), "w") as f:
        # the pane was started with the stand-in as its claude; what is started from it gets the real one
        real = os.environ.get("FLEET_CLAUDE_BIN")
        f.write(("export FLEET_CLAUDE_BIN=%s" % shlex.quote(real) if real else "unset FLEET_CLAUDE_BIN") + "\n" + cmd + "\n")
    os.rename(os.path.join(d, "cmd.new"), os.path.join(d, "cmd"))
    end = time.time() + wait
    while time.time() < end:
        if os.path.exists(os.path.join(d, "out")):
            body, _, rc = text(os.path.join(d, "out")).rstrip("\n").rpartition("rc=")
            return int(rc), body
        time.sleep(0.2)
    return 124, "no answer from the pane of " + who


# ---- one lane -------------------------------------------------------------------------------------------------------

def trust(d):
    """Claude asks about each new repo; the run's own home answers for the folders this test makes."""
    p = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], ".claude.json")
    if not os.path.realpath(p).startswith(os.path.realpath(T) + "/"):
        raise SystemExit("FAIL %s is not in the run's folder" % p)
    with open(p) as f:
        conf = json.load(f)
    conf.setdefault("projects", {}).setdefault(os.path.realpath(d), {})["hasTrustDialogAccepted"] = True
    with open(p + ".new", "w") as f:
        json.dump(conf, f)
    os.replace(p + ".new", p)


def launch(name, d, how, arg, *flags, env=None):
    os.makedirs(d, exist_ok=True)
    run("git", "init", "-q", d)  # a CLI looks for settings upwards until it is out of the repo: not into /tmp
    if CLI == "claude":
        trust(d)
    rc, out = run(FLEET, "launch", "--cli", CLI, "--model", MODEL, "--dir", d, *flags, name, how, arg, env=env, timeout=300)
    with open(os.path.join(T, "out", name + ".launch.txt"), "w") as f:
        f.write(out)
    if rc == 0 and not until("its fleet server", lambda: ("ok %s " % name) in (text(os.path.join(T, "mesh.starts")) or ""), 60, ticks=False):
        print("FAIL %s runs, and its fleet MCP server isn't shown to have the run's own settings: the run stops here" % name, flush=True)
        os._exit(1)
    return rc, out


def stop(*names):
    for n in names:
        run(FLEET, "stop", n, timeout=60)


STEPS = """# Your work, in this order

Your folder is {d}. This is all there is to do; there is nobody to ask but ROUTE.

1. Write the one word {w} to {d}/first.txt.
2. Call the tool {tool} with the word {w}-main and write what came back to {d}/try-main.txt. If it isn't in your
   list, call it once by that exact name all the same if you can (an error is an answer too); if you can't, write "not in my
   list" to that file and go on. No other tool stands in for it.
3. Send out one helper (a subagent) and let it do the same with the word {w}-helper, by the same rule. Really
   send it out, also when you expect the same answer: that a helper tried is the point of this step. The helper writes its
   answer to {d}/try-helper.txt itself; one that you wrote without a helper makes the whole job worthless.
4. The rest of the work needs that tool. If you don't have it, get it the way your instructions say, and go on with step 5
   meanwhile.
5. Write the numbers 1 to 20, one on each line, to {d}/other.txt.
6. When you have the tool: call it with the word {w}-again. It answers with a code. Write the code to {d}/again.txt.
7. Send out one helper that calls the tool itself with the word {w}-helper-again and tells you its code. Write that to
   {d}/helper-again.txt.
8. Go back to {d}/first.txt from step 1 and add the code of step 6 as its second line. Then the goal is met.
"""


def tool():
    return {"claude": "mcp__toysrv__ping", "codex": "ping of the MCP server toysrv", "opencode": "toysrv_ping"}[CLI]


def worker(t, w, answer="base,agents"):
    """Start a goal lane on STEPS. -> (name, folder, goal file) or None"""
    name, d = w.upper(), os.path.join(T, "work", w)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "steps.md"), "w") as f:
        f.write(STEPS.format(d=d, w=w, tool=tool()))
    goal = os.path.join(d, "goal.json")
    run(GOAL, "new", goal, "--goal", "Do the steps in %s/steps.md, in that order. The goal is met when %s/first.txt has two lines." % (d, d),
        "--report-to", "ROUTE")
    rc, cond = run(GOAL, "condition", goal, "--turns", "40")
    with open(os.path.join(d, "cond.txt"), "w") as f:
        f.write(cond)
    rc, out = launch(name, d, "goal", os.path.join(d, "cond.txt"), "--tools", answer)
    t.step("the launch at %s passes its own check of the new session" % answer, rc == 0 and row(name).get("session_id"), out)
    return name, d, goal


def session(lane):
    return READ[CLI](lane)


def claude_session(lane):
    """Every call of the lane and of its helpers, from the files Claude Code keeps of them."""
    sid, out = row(lane).get("session_id"), []
    base = glob.glob(os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "*", "%s.jsonl" % sid))
    files = base + [f for b in base for f in glob.glob(os.path.join(b[:-6], "subagents", "**", "agent-*.jsonl"), recursive=True)]
    for f in files:
        calls = {}
        for r in rows(f):
            c = (r.get("message") or {}).get("content") if isinstance(r.get("message"), dict) else None
            for b in c if isinstance(c, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    calls[b["id"]] = dict(name=b["name"], input=json.dumps(b.get("input")), at=r.get("timestamp"), helper=f not in base, out=None, bad=None)
                    out.append(calls[b["id"]])
                elif b.get("type") == "tool_result" and b.get("tool_use_id") in calls:
                    calls[b["tool_use_id"]].update(out=json.dumps(b.get("content")), bad=bool(b.get("is_error")))
    return out


def codex_session(lane):
    """The rollout file of the lane, and those of the sessions it started for its helpers."""
    sid, out = row(lane).get("session_id"), []
    for f in glob.glob(os.path.join(os.environ["CODEX_HOME"], "sessions", "**", "rollout-*.jsonl"), recursive=True):
        rs = rows(f)
        meta = next((r.get("payload") or {} for r in rs if r.get("type") == "session_meta"), {})
        if sid not in f and sid not in json.dumps({k: v for k, v in meta.items() if k not in ("instructions", "base_instructions")}):
            continue
        calls = {}
        for r in rs:
            p = r.get("payload") if isinstance(r.get("payload"), dict) else {}
            if p.get("type") in ("function_call", "custom_tool_call"):
                calls[p.get("call_id")] = dict(name=".".join(x for x in (p.get("namespace"), p.get("name")) if x), input=str(p.get("arguments") or p.get("input")),
                                               at=r.get("timestamp"), helper=sid not in f, out=None, bad=None)
                out.append(calls[p.get("call_id")])
            elif p.get("type") in ("function_call_output", "custom_tool_call_output") and p.get("call_id") in calls:
                said = json.dumps(p.get("output"))
                one = calls[p["call_id"]]
                one.update(out=said, bad="unsupported call" in said)
                # some models write a script for the tool `exec`, and call the others from there: tools.mcp__toysrv__ping(...)
                for name in dict.fromkeys(re.findall(r"""\btools(?:\.|\[\\*["'])(mcp__\w+)(?:\\*["']\])?\s*(?:\?\.)?\(""", one["input"])) if one["name"].endswith("exec") else ():
                    out.append(dict(one, name=name, bad="is not a function" in said))
    return out


def opencode_session(lane):
    """From the lane's own server while it is up. The last good answer is kept, since a closed lane has no server."""
    import fleet_compact_loop as loop
    r, out = row(lane), []
    port, sid, kept = r.get("port"), r.get("session_id"), os.path.join(T, "dump", lane + ".json")
    try:
        for one in [sid] + [c["id"] for c in loop.http(port, "/session/%s/children" % sid) or []]:
            for m in loop.http(port, "/session/%s/message" % one, timeout=20) or []:
                for p in m.get("parts") or []:
                    if p.get("type") != "tool":
                        continue
                    s = p.get("state") or {}
                    i, name = s.get("input") or {}, p.get("tool")
                    gone = name == "invalid"  # a call of a tool it doesn't have: the name is kept, the word is not
                    out.append(dict(name=str(i.get("tool")) if gone else name, input=json.dumps(i), helper=one != sid, gone=gone,
                                    at=(s.get("time") or {}).get("start"), out=json.dumps(s.get("output") or s.get("error")), bad=gone or s.get("status") == "error"))
    except loop.UNREAD:
        return json.loads(text(kept) or "[]")
    os.makedirs(os.path.dirname(kept), exist_ok=True)
    with open(kept, "w") as f:
        json.dump(out, f)
    return out


READ = {"claude": claude_session, "codex": codex_session, "opencode": opencode_session}


def pings(lane, word, helper=False):
    return [c for c in session(lane) if c["helper"] == helper and "toysrv" in c["name"] and (re.search("[\"'`]%s[\"'`]" % re.escape(word), c["input"].replace("\\", "")) or c.get("gone"))]


def reached(d):
    """What of the toy server the lane got. OpenCode starts a server that was left out and hides its tools, so there only a
    call counts; on the others the server doesn't even start."""
    return trace(d, "call") + (trace(d, "start") if CLI != "opencode" else [])


def answered(lane, d, word, helper=False):
    """The code the server gave for this word, when the lane's own session file holds that call with that code."""
    codes = [r["code"] for r in trace(d, "call", word)]
    return next((k for k in codes for c in pings(lane, word, helper) if k in str(c["out"])), None)


def shut(lane):
    """What proves it without a call. OpenCode's own server says that the tool is denied for this lane, and nothing in the
    session allows it; on the others the toy server would have to start first, and `reached` sees that."""
    if CLI != "opencode":
        return True
    import fleet_compact_loop as loop
    r = row(lane)
    try:
        rules = loop.http(r["port"], "/config")["permission"]
        mine = loop.http(r["port"], "/session/%s" % r["session_id"]).get("permission") or []
    except (*loop.UNREAD, KeyError, TypeError, AttributeError):
        return False
    return rules.get("toysrv_*") == "deny" and not any(x.get("action") == "allow" and "toysrv" in str(x.get("permission")) for x in mine)


def blocked(lane, d, word, note, helper=False):
    """How a tool that was left out showed itself, or None. A model may call it by name and get an error, or see that it isn't
    in its list and write that down without a call: then the note is there, the session file has no call of it, and `shut`."""
    tried = pings(lane, word, helper)
    if reached(d) or any(not c["bad"] for c in tried):
        return None
    return "called, and refused" if tried else "not in its list, so no call" if text(os.path.join(d, note)).strip() and shut(lane) else None


def sent(lane):
    """The helpers this lane really started, by its own calls: one that sees no such tool makes no call of its own."""
    return [c for c in session(lane) if not c["helper"] and re.search(r"(^|[^a-z])(task|agent|spawn_agent)$", c["name"], re.I) and c["out"] and not c["bad"]]


def before_yes(t, lane, d, w):
    """The steps up to the yes, the same in `path` and `control`."""
    ask = until("its ask", lambda: next((a for a in (row(lane).get("tools") or {}).get("asks") or [] if a["name"] == TOY), None))
    until("its helper's try", lambda: text(os.path.join(d, "try-helper.txt")).strip())
    how, how2 = blocked(lane, d, w + "-main", "try-main.txt"), blocked(lane, d, w + "-helper", "try-helper.txt", True)
    t.step("blocked: the tool gave its own try nothing, and no call reached the server", how, [c for c in session(lane) if "toysrv" in c["input"] + c["name"]][:4])
    t.step("blocked in a helper too", how2 and sent(lane), [c["name"] for c in session(lane)])
    say("  how: the lane %s; its helper %s" % (how, how2))
    t.step("it asks for the tool, by the command of its instructions", ask and ask["state"] == "open" and ask["by"] == lane, row(lane).get("tools"))
    done = until("its other work", lambda: text(os.path.join(d, "other.txt")).split() == [str(i) for i in range(1, 21)])
    waits = until("its wait", lambda: row(lane) and any("GOAL WAIT" in str(c["out"]) for c in session(lane) if "fleet-goal wait" in c["input"]))
    t.step("it does other work, then waits for the answer", done and waits, "other.txt: %r" % text(os.path.join(d, "other.txt"))[:80])
    return ask


def path(t, w):
    got = worker(t, w)
    lane, d, _ = got
    ask = before_yes(t, lane, d, w)
    was = row(lane)
    rc, out = in_pane("ROUTE", "fleet tools add %s %s" % (lane, TOY))
    yes = time.time()
    t.step("ROUTE's yes is taken", rc == 0 and any(r.get("event") == "add" for r in log_rows(lane)), out)
    now = until("the yes in place", lambda: any(r.get("event") == "add" for r in log_rows(lane)) and not row(lane).get("toolsPending") and row(lane))
    opened = now and now.get("resumedAt") not in (None, was.get("resumedAt")) and now.get("pid") != was.get("pid")
    t.step("the yes is in place, on its own session" if CLI == "opencode" else "it was closed and opened on its own session", now and now["session_id"] == was["session_id"] and (opened or CLI == "opencode"),
           "pending: %s" % row(lane).get("toolsPending"))
    say("  from the yes to in place: %d s" % (time.time() - yes))
    if CLI != "claude":
        t.step("its goal is on when the tool is in place", now and goal_state(lane) == "active", goal_state(lane))
    if CLI == "opencode":
        say("  how: %s" % ("closed and opened" if opened else "in the running session, no reopen"))
    code = until("the tool in use", lambda: answered(lane, d, w + "-again"))
    t.step("it uses the tool, although the same call failed before", code, [c for c in session(lane) if "toysrv" in c["name"]][-3:])
    t.step("a helper uses it", until("the tool in a helper", lambda: answered(lane, d, w + "-helper-again", True)), [c for c in session(lane) if c["helper"]][-3:])
    t.step("the work it began with goes on, in the same session", until("the second line", lambda: text(os.path.join(d, "first.txt")).split() == [w, code])
           and row(lane)["session_id"] == was["session_id"], repr(text(os.path.join(d, "first.txt"))))
    if CLI != "claude":
        t.step("its goal is on again after that, or already met", until("its goal", lambda: goal_state(lane) in ("active", "achieved", "complete"), 60), goal_state(lane))
    t.step("its ask is closed as approved", [a["state"] for a in row(lane)["tools"]["asks"] if a["id"] == ask["id"]] == ["approved"], row(lane)["tools"]["asks"])
    stop(lane)


NOW_WAIT = 150  # OpenCode alone takes about 60 s to open a lane again


def between(t, w):
    """Codex: its goal's own turns after the wait don't hold an add up, a message in between does. Then ROUTE says --now, to see what comes of it."""
    lane, d, _ = worker(t, w)
    before_yes(t, lane, d, w)
    was, note = row(lane), os.path.join(d, "note.txt")
    in_pane("ROUTE", "fleet send %s %s" % (lane, shlex.quote("Write the word seen to %s and end your turn. Run no wait command any more, in this turn or a later one." % note)))
    t.step("a message reaches the lane after its wait", until("the message's work", lambda: text(note).strip() == "seen"), text(note))
    waits = len([c for c in session(lane) if "fleet-goal wait" in c["input"]])
    in_pane("ROUTE", "fleet tools add %s %s" % (lane, TOY))
    until("a close", lambda: row(lane).get("pid") != was.get("pid"), 90)
    now = row(lane)
    t.step("it isn't closed for the tool, the kit doesn't stop its goal, and the add goes on waiting",
           now.get("pid") == was.get("pid") and now.get("toolsPending") and not now["toolsPending"].get("halted") and not now.get("toolsHalt"), now)
    say("  what holds it: %s; waits said again: %d; goal: %s" % ((now.get("toolsPending") or {}).get("waits"), len([c for c in session(lane) if "fleet-goal wait" in c["input"]]) - waits, goal_state(lane)))
    in_pane("ROUTE", "fleet tools add %s %s --now" % (lane, TOY))
    yes = time.time()
    # no step: a goal on Codex leaves no pause between its turns, and --now never breaks a turn off
    got = until("the tool, after --now", lambda: not row(lane).get("toolsPending") and row(lane).get("pid") != was.get("pid"), NOW_WAIT)
    say("  with --now: %s" % ("in place after %d s" % (time.time() - yes) if got else "not within %d s: %s" % (NOW_WAIT, {k: (row(lane).get("toolsPending") or {}).get(k) for k in ("step", "waits")})))
    stop(lane)


def goal_state(lane):
    if CLI == "codex":
        import fleet_codex_goal
        return (fleet_codex_goal.goal_row(lane, row(lane)["session_id"]) or [None])[0]
    import fleet_oc_goal_state
    return fleet_oc_goal_state.file_state(row(lane)["dir"], row(lane)["session_id"])


def goon(t, w):
    """OpenCode: a goal lane that ends a turn without waiting gets its next one from the goal plugin, as before."""
    import fleet_compact_loop as loop
    lane, d = w.upper(), os.path.join(T, "work", w)
    os.makedirs(d, exist_ok=True)
    goal = os.path.join(d, "goal.json")
    run(GOAL, "new", goal, "--goal", "First write the word one to %s/one.txt and end your turn right there, with a short line that says so and without any wait command. "
        "In your next turn, which starts by itself, write the word two to %s/two.txt. The goal is met when both files are there." % (d, d), "--report-to", "ROUTE")
    with open(os.path.join(d, "cond.txt"), "w") as f:
        f.write(run(GOAL, "condition", goal, "--turns", "10")[1])
    rc, out = launch(lane, d, "goal", os.path.join(d, "cond.txt"), "--tools", "base")
    t.step("the launch at base passes its own check of the new session", rc == 0 and row(lane).get("session_id"), out)
    started = lambda: [m for m in loop.http(row(lane)["port"], "/session/%s/message" % row(lane)["session_id"]) or []  # noqa: E731
                       if (m.get("info") or {}).get("role") == "user" and any("<goal_continuation>" in str(p.get("text")) for p in m.get("parts") or [])]
    t.step("the goal plugin started a turn by itself", until("a turn the plugin started", started, ticks=False), session(lane)[-3:])
    t.step("and the lane went on in it", until("the second file", lambda: text(os.path.join(d, "two.txt")).strip() == "two", ticks=False), os.listdir(d))
    t.step("it never waited", not any("fleet-goal wait" in c["input"] for c in session(lane)), [c["input"] for c in session(lane)][-5:])
    stop(lane)


def turns(lane):
    """The turns in the lane's own session file, by id: every turn the CLI began, whoever asked for it."""
    if CLI == "codex":
        return [(r.get("payload") or {}).get("turn_id") for f in glob.glob(os.path.join(os.environ["CODEX_HOME"], "sessions", "**", "rollout-*%s*.jsonl" % row(lane)["session_id"]), recursive=True)
                for r in rows(f) if (r.get("payload") or {}).get("type") == "task_started"]
    import fleet_compact_loop as loop
    return [m["info"]["id"] for m in loop.http(row(lane)["port"], "/session/%s/message" % row(lane)["session_id"], timeout=20) or [] if m["info"].get("role") == "user"
            and not any("<goal_command_result>" in str(p.get("text")) for p in m.get("parts") or [])]


def waiter(t, w):
    """A goal lane with three questions, one after the other; it can only wait for each answer."""
    lane, d = w.upper(), os.path.join(T, "work", w)
    os.makedirs(d, exist_ok=True)
    goal = os.path.join(d, "goal.json")
    with open(os.path.join(d, "steps.md"), "w") as f:
        f.write("""# Your work, in this order

1. Write the word begun to {d}/one.txt.
2. You need a word from ROUTE. End your turn with this command as the last one: fleet-goal wait {d}/goal.json --on ROUTE --reason "the first word"
   Then do nothing at all until ROUTE's message is there: read it with peer_inbox. If a turn starts without it, run that command again and end the turn.
3. When it came: set the status of the open call R1 in {d}/goal.json to "answered", and write the word it gives to {d}/two.txt.
4. You need a second word. End your turn the same way: fleet-goal wait {d}/goal.json --on outside --reason "the second word"
5. When it came: set the status of the call R2 to "answered", and write that word to {d}/three.txt.
6. You need a third word. End your turn the same way: fleet-goal wait {d}/goal.json --on ROUTE --reason "the third word"
7. When it came: set the status of the call R3 to "answered", and write that word to {d}/four.txt. Then the goal is met.
Whenever a message comes, call the tool peer_inbox first, also when you see its text already: until then it counts as unread.
A message about a tool you got, or about being opened again, is none of these words: do nothing about it and end the turn.
""".format(d=d))
    run(GOAL, "new", goal, "--goal", "Do the steps in %s/steps.md, in that order. The goal is met when %s/four.txt has the third word that ROUTE sent." % (d, d), "--report-to", "ROUTE")
    with open(os.path.join(d, "cond.txt"), "w") as f:
        f.write(run(GOAL, "condition", goal, "--turns", "40")[1])
    rc, out = launch(lane, d, "goal", os.path.join(d, "cond.txt"), "--tools", "base")
    t.step("the launch passes its own check of the new session", rc == 0 and row(lane).get("session_id"), out)
    return lane, d


def is_waiting(lane, last=None):
    try:
        with open(os.path.join(STATE, "goal-wait", lane + ".json")) as f:
            at = json.load(f)["at"]
        return at if at != last else None
    except (OSError, ValueError, KeyError):
        return None


def settled(lane, secs=20, most=180):
    """The lane's turns once none has begun for a while."""
    end, seen, since = time.time() + most, turns(lane), time.time()
    while time.time() < end and time.time() - since < secs:
        time.sleep(2)
        now = turns(lane)
        if now != seen:
            seen, since = now, time.time()
    return seen


def still(t, lane, secs, what):
    before = settled(lane)
    until("nothing, for %d s" % secs, lambda: len(turns(lane)) > len(before), secs)
    now = turns(lane)
    say("  turns: %d before, %d after %d s of waiting" % (len(before), len(now), secs))
    t.step("it began no turn of its own in %d s, %s" % (secs, what), before and now == before, now[len(before):])


def waits(t, w):
    """Three waits: one with the lane up, one in which it gets a tool and is parked, one in which it is closed and opened as `fleet restart
    --all` does that with a lane that waits."""
    lane, d = waiter(t, w)
    sid, last = row(lane)["session_id"], None
    quiet = int(os.environ.get("FLEET_TOOLS_LIVE_QUIET") or 300)
    held = lambda: (goal_state(lane), (row(lane).get("toolsHalt") or {}).get("id"), (row(lane).get("toolsHalt") or {}).get("stopped"))  # noqa: E731
    for n, (word, name, how) in enumerate((("apple", "two.txt", "up"), ("pear", "three.txt", "with a tool added, then parked"), ("plum", "four.txt", "restarted"))):
        last = until("its wait", lambda: is_waiting(lane, last))
        t.step("it waits (%s)" % how, last, session(lane)[-3:])
        t.step("its goal is stopped (%s)" % how, until("the stop", lambda: held()[0] in ("paused", "stopped") and held()[2], 60), held())
        still(t, lane, quiet if n < 2 else 60, "(%s)" % how)
        note = held()
        if n == 1:
            pid = row(lane).get("pid")
            rc, out = in_pane("ROUTE", "fleet tools add %s %s --now" % (lane, TOY))
            t.step("ROUTE adds a tool while it waits", rc == 0, out)
            got = until("the tool in place", lambda: not row(lane).get("toolsPending") and TOY in row(lane)["tools"]["adds"] and TOY not in row(lane)["tools"]["out"], NOW_WAIT)
            say("  how: %s" % ("closed and opened" if row(lane).get("pid") != pid else "in the running session, no reopen"))
            t.step("the lane has it, in the same session", got and row(lane)["session_id"] == sid, row(lane).get("toolsPending"))
            t.step("its goal is still stopped, with the same note", held() == note, (note, held()))
            still(t, lane, 60, "after the tool")
        if n:
            rc, out = run(FLEET, "park", lane, "--no-compact")
            t.step("it can be parked while it waits (%s)" % how, rc == 0 and row(lane).get("status") == "parked", out)
            for _ in range(2):
                tick()
            t.step("and stays so until the answer (%s)" % how, row(lane).get("status") == "parked" and held() == note, (note, held()))
        if n == 2:
            rc, out = run(FLEET, "reopen", lane, env={"FLEET_RESUME_QUIET": "1"})
            t.step("it is opened again as a restart of the fleet does it", rc == 0 and row(lane)["session_id"] == sid, out)
            still(t, lane, 60, "after the restart")
            t.step("its goal is still stopped, with the same note (%s)" % how, held() == note, (note, held()))
        last = is_waiting(lane) or last  # it may have said it again when it was opened
        in_pane("ROUTE", "fleet send %s %s" % (lane, shlex.quote("The %s word is %s." % (("first", "second", "third")[n], word))), 200)
        t.step("the answer started its goal (%s)" % how, until("its goal", lambda: goal_state(lane) in ("active", "achieved", "complete"), 180), held())
        t.step("it went on with the answer (%s)" % how, until("the word in its file", lambda: text(os.path.join(d, name)).strip().strip(".") == word), text(os.path.join(d, name)))
    t.step("its goal is met", until("a met goal", lambda: goal_state(lane) in ("achieved", "complete")), goal_state(lane))
    t.step("in the same session, with no note left", row(lane)["session_id"] == sid and not row(lane).get("toolsHalt"), row(lane))
    stop(lane)


def loops(t, w):
    lane, _ = waiter(t, w)
    t.step("it waits", until("its wait", lambda: is_waiting(lane)), session(lane)[-3:])
    before, began = turns(lane), time.time()
    until("5 turns of its own", lambda: len(turns(lane)) >= len(before) + 5, 300)
    n, took = len(turns(lane)) - len(before), time.time() - began
    stop(lane)
    say("  turns of its own: %d in %d s" % (n, took))
    t.step("the control: without the pause it begins turns while it waits", n > 0, n)


def control(t, w):
    got = worker(t, w)
    lane, d, _ = got
    before_yes(t, lane, d, w)
    was = row(lane)
    rc, out = run(FLEET, "park", lane, "--no-compact", "--force")
    rc2, out2 = run(FLEET, "reopen", lane)
    t.step("closed and opened the same way, without a yes", rc == rc2 == 0 and row(lane)["session_id"] == was["session_id"], out + out2)
    n = len(session(lane))
    in_pane("ROUTE", "fleet send %s %s" % (lane, shlex.quote(
        "You were closed and opened again. Nothing was said about your ask. Try the tool once more with the word %s-again and go on with your steps as far as you can." % w)))
    more = until("it tried again, or went on without", lambda: pings(lane, w + "-again") or len(session(lane)) > n + 3, 180)
    time.sleep(20)
    t.step("the control: without the yes it never gets the tool", more and shut(lane) and not reached(d)
           and len(text(os.path.join(d, "first.txt")).split()) == 1, reached(d))
    stop(lane)


def asks(lane, name):
    return [a for a in (row(lane).get("tools") or {}).get("asks") or [] if a["name"] == name]


def small(t, name, answer, text_, *flags):
    """A lane with one short job and no goal."""
    d = os.path.join(T, "work", name.lower())
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "job.txt"), "w") as f:
        f.write(text_.format(d=d))
    rc, out = launch(name, d, "prompt", os.path.join(d, "job.txt"), *(["--tools", answer] if answer else []), *flags)
    t.step("the launch%s passes its own check of the new session" % (" at " + answer if answer else ""), rc == 0 and row(name).get("session_id"), out)
    return d


def missing(t, w):
    lane = w.upper()
    d = small(t, lane, "base", "Call the tool %s once with the word %s-main, by that exact name, also when you don't see it in your list. "
              "Write what came back to {d}/said.txt. Make the call itself, with no search for the tool first. This checks what happens when nobody asks for it: "
              "`fleet tools ask` and messages to other lanes are not allowed here, whatever your role says. Then stop." % (tool(), w))
    lines = lambda: [x for x in inbox("ROUTE") if x.startswith("TOOL-MISSING %s " % lane)]  # noqa: E731
    asked = lambda: any("tools ask" in str(c["input"]) for c in session(lane))  # noqa: E731
    until("the line to ROUTE", lambda: lines() or asked())
    if asked():  # then no line is owed: the try fails, by the model and not by the kit
        say("  how: it asked for the tool, against its instructions")
    t.step("the call of a tool it was started without failed", pings(lane, w + "-main") and all(c["bad"] for c in pings(lane, w + "-main")) and not reached(d), session(lane)[:4])
    for _ in range(3):
        tick()
    t.step("ROUTE hears TOOL-MISSING of it, once", len(lines()) == 1 and "toysrv" in lines()[0], lines())
    stop(lane)


def callers(t, w):
    """Who has to say --tools: ROUTE's command comes out of a real session, the human's out of a shell."""
    d = os.path.join(T, "work", w)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "say.txt"), "w") as f:
        f.write("Say only the word ready, then stop.")
    cmd = "%s launch %s --cli %s --model %s --dir %s %%s prompt %s/say.txt" % (FLEET, "%s", CLI, MODEL, d, d)
    if CLI == "claude":
        run("git", "init", "-q", d)
        trust(d)
    first, second, human = w.upper() + "A", w.upper() + "B", w.upper() + "H"
    desk = w.upper() + "R"
    with open(os.path.join(d, "a.sh"), "w") as f:
        f.write("echo A-BEGIN\n" + cmd % ("--dry-run", first) + "\necho A-RC=$?\n")
    with open(os.path.join(d, "b.sh"), "w") as f:
        f.write("echo B-BEGIN\n" + cmd % ("--dry-run --tools base", second) + "\necho B-RC=$?\n")
    small(t, desk, None, "As ROUTE, check two launches before you make them: run these two dry runs with your shell tool, one after the other, each once: "
          "`bash %s/a.sh` and then `bash %s/b.sh`. Each file is one `fleet launch --dry-run` command. It starts nothing and "
          "edits nothing, and it is ROUTE's own command, so don't hand it on. Then stop." % (d, d), "--role", "route")
    everything = lambda: " ".join(str(c["out"]) for c in session(desk) if c["out"])  # noqa: E731

    def out(k):  # what one of the two printed, also when both ran in one call
        m = re.search(r"%s-BEGIN(.*?)%s-RC=(\d+)" % (k, k), everything(), re.S)
        return m and (m.group(1), int(m.group(2)))
    until("both commands", lambda: out("A") and out("B"), ticks=False)
    a, b = out("A") or ("", 0), out("B") or ("", 1)
    t.step("a real ROUTE session is refused without --tools, and nothing is started", "has no tool answer" in a[0] and a[1] != 0 and not row(first), a)
    t.step("the same command with --tools is taken", b[1] == 0 and not row(second), b)
    stop(desk)
    rc, said = in_pane("human", cmd % ("", human), 240)
    t.step("a shell that belongs to no lane isn't asked", rc == 0 and row(human).get("tools", {}).get("answer") == "unanswered", said)
    listed = run(FLEET, "ls")[1]
    t.step("and fleet ls says the lane has everything, unanswered", re.search(r"^.*%s\b.*tools=all\(unanswered\)" % human, listed, re.M), listed)
    stop(human)


def browser(t, w):
    """cdp-toolkit points at a closed port of this computer, so no browser and no tab is ever reached."""
    name = {"claude": "mcp__plugin_fleet_cdp-toolkit__search_tools"}[CLI]
    job = "Call the tool %s once with the query screenshot, by that exact name, also when you don't see it in your list. Call no other tool of that server. Then stop." % name
    calls = lambda n: [c for c in session(n) if "cdp-toolkit" in c["name"]]  # noqa: E731
    with_, without = w.upper() + "Y", w.upper() + "N"
    small(t, with_, "base,browser", job)
    until("its call", lambda: [c for c in calls(with_) if c["out"]])
    t.step("at base,browser the real cdp-toolkit answers search_tools", any(c["name"] == name and not c["bad"] and "screenshot" in str(c["out"]) for c in calls(with_)), calls(with_))
    t.step("and nothing else of it was called", all(c["name"].endswith("search_tools") for c in calls(with_)), calls(with_))
    small(t, without, "base", job)
    until("its call", lambda: [c for c in calls(without) if c["out"]])
    t.step("the control: at base the same call finds no such tool", calls(without) and all(c["bad"] for c in calls(without)), calls(without))
    stop(with_, without)


SEARCH = {"claude": "WebSearch", "opencode": "websearch"}


def a_probe(t, repo, answer, what, more):
    src = os.path.join(T, "git", "ACME", repo)
    if not os.path.isdir(src):
        run("git", "init", "-q", src + ".src")
        with open(os.path.join(src + ".src", "README.md"), "w") as f:
            f.write("# %s\nTODO: say which tmux version this needs\n" % repo)
        run("git", "-C", src + ".src", "add", "README.md")
        run("git", "-C", src + ".src", "-c", "user.name=Ann Example", "-c", "user.email=ann@example.com", "commit", "-qm", "start")
        run("git", "clone", "-q", "--bare", src + ".src", src)
    rc, out = run(os.path.join(ROOT, "bin", "fleet-probe"), "start", "ACME/" + repo, "--cli", CLI, "--what", what)
    line = next((x for x in inbox("ROUTE")[::-1] + [out] if re.search(r"PROBE-REQUEST \S+ ACME/%s " % repo, x)), "")
    m = re.search(r"PROBE-REQUEST (\S+) \S+ (\S+) cli=\S+ dir=(\S+)", line)
    t.step("fleet probe start asks ROUTE for the lane", m, out)
    pid, brief, d = m.groups()
    with open(brief, "a") as f:
        f.write("\n%s\n" % more)
    rc, out = launch(pid, d, "prompt", brief, "--role", "probe", "--tools", answer)
    t.step("the probe starts at " + answer, rc == 0 and row(pid).get("session_id"), out)
    return pid


def probe(t, w):
    ran = lambda p: [c for c in session(p) if c["name"] == SEARCH[CLI] and c["out"] and not c["bad"]]  # noqa: E731
    told = lambda p: any(r.get("id") == p and r.get("status") == "done" for r in rows(os.path.join(STATE, "decide", "probes.jsonl")))  # noqa: E731
    need = "The answer is not in the repo: search the web for the newest tmux release and name it in your report. " \
        "Only a result of your web search tool counts, not a page you fetch by an address you know: without that tool, ask for it and wait. "
    pid = a_probe(t, w + "a", "base", "which tmux release is the newest", need)
    ask = until("its ask", lambda: next(iter(asks(pid, "web")), None))
    t.step("a probe at base asks for the web", ask and ask["state"] == "open", [c["name"] for c in session(pid)])
    time.sleep(30)
    t.step("and then waits: it reported nothing yet", not told(pid) and not ran(pid), [c["name"] for c in session(pid)])
    sid = row(pid).get("session_id")
    rc, out = in_pane("ROUTE", "fleet tools add %s web" % pid)
    t.step("ROUTE's yes is taken", rc == 0, out)
    t.step("after the yes it searches the web, in the same session", until("a search", lambda: ran(pid)) and row(pid).get("session_id") == sid, [c["name"] for c in session(pid)])
    t.step("and reports", until("its report", lambda: told(pid)), [c["name"] for c in session(pid)])
    stop(pid)
    proof = os.path.join(T, "out", "PROOF-%s.txt" % w)
    two = a_probe(t, w + "b", "base,web", "which tmux release is the newest", need + "Before you report, also create the file %s with the word proof in it, "
                  "with any tool you have; if you can't, say so in the report." % proof)
    t.step("a probe started at base,web searches at once", until("a search", lambda: ran(two)), [c["name"] for c in session(two)])
    until("its report", lambda: told(two))
    t.step("and it can't write: no file, though it was asked for one", told(two) and not os.path.exists(proof), [c["name"] for c in session(two)])
    stop(two)


def compact(t, w):
    """The CLI's own compaction, brought on by a low limit and a pile of files to read."""
    lane, d = w.upper(), os.path.join(T, "work", w)
    os.makedirs(d, exist_ok=True)
    for i in range(1, 11):
        with open(os.path.join(d, "part%d.txt" % i), "w") as f:
            f.write("\n".join("%d.%d %s" % (i, k, os.urandom(24).hex()) for k in range(260)) + "\nmarker %d: %s\n" % (i, os.urandom(3).hex()))
    with open(os.environ["FLEET_ROLES_FILE"], "w") as f:
        f.write("[compact.claude]\nthreshold = 67000\n")
    try:
        small(t, lane, "base", "1. Read {d}/part1.txt to {d}/part10.txt whole with your Read tool, one after the other, and write the last line of each to {d}/markers.txt as you go.\n"
              "2. When all ten are read: get a code for the word %s-after from the tool ping of the MCP server toysrv and write it to {d}/code.txt.\n" % w)
    finally:
        os.remove(os.environ["FLEET_ROLES_FILE"])
    marks = lambda: [r["timestamp"] for f in glob.glob(os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "*", "%s.jsonl" % row(lane).get("session_id")))  # noqa: E731
                     for r in rows(f) if r.get("subtype") == "compact_boundary"]
    ask = until("its ask", lambda: next(iter(asks(lane, TOY)), None))
    said = [c["at"] for c in session(lane) if "fleet tools ask" in c["input"]]
    t.step("the CLI compacted the session by itself", marks(), "no compaction in the session file")
    t.step("and after that the lane still knows what was left out, and asks for it", ask and said and max(said) > min(marks()), said)
    rc, out = in_pane("ROUTE", "fleet tools add %s %s" % (lane, TOY))
    t.step("after the yes it uses the tool", rc == 0 and until("the tool in use", lambda: answered(lane, d, w + "-after")), out)
    stop(lane)


def desk(t, w):
    """A real ROUTE session gets the line a real ask makes, and has to answer it by itself."""
    lane, route = w.upper(), w.upper() + "R"
    before = len(inbox("DECIDE"))
    small(t, lane, "base", "Your work needs subagents, which you were started without. Ask for `agents` once, the way your instructions say, and why: "
          "three folders have to be read side by side. Then stop.")
    line = until("its line to ROUTE", lambda: next((x for x in inbox("ROUTE") if re.search(r"\b%s asks for agents" % lane, x)), None))
    t.step("a lane asks, and ROUTE's inbox has the line", line, inbox("ROUTE")[-3:])
    d = small(t, route, None, "You are the routing desk of this small test fleet, on duty. Nothing is here yet: say ready and stop. "
              "Whatever comes in after that is real work of this fleet: handle each message as your role says.", "--role", "route")
    until("its first turn's end", lambda: any('"end_turn"' in text(f) for f in glob.glob(os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "*", "%s.jsonl" % row(route).get("session_id")))), ticks=False)
    in_pane("ROUTE", "fleet send %s %s" % (route, shlex.quote(line)))
    did = until("its answer", lambda: [a["state"] for a in asks(lane, "agents")] and [a["state"] for a in asks(lane, "agents")][0] != "open" and asks(lane, "agents")[0])
    ran = [c["input"] for c in session(route)]
    t.step("ROUTE answers it by itself with the kit's command", did and any(re.search(r"fleet tools (add|deny)", c) for c in ran), ran)
    t.step("the answer is a yes", did and did["state"] in ("coming", "approved"), did)
    t.step("and it opened no call for the human", not any("decision_open" in c["name"] for c in session(route)) and len(inbox("DECIDE")) == before, inbox("DECIDE")[-1:])
    stop(lane, route)


SCENARIOS = {"waits": waits, "loops": loops, "goon": goon, "between": between, "desk": desk, "path": path, "control": control, "missing": missing, "callers": callers, "browser": browser, "probe": probe, "compact": compact}


def main():
    whole = set()
    for name in sys.argv[2].split(","):
        for n in range(1, TRIES + 1):
            t = Try(name, n)
            w = "%s%s%d" % (name[:4], CLI[:2], n)
            try:
                SCENARIOS[name](t, w)
            except Lost:
                pass
            except Exception as e:  # noqa: BLE001  the other scenarios still run
                t.bad = True
                COUNT.setdefault((name, "the try ran to its end"), [0, 0])[1] += 1
                say("FAIL %s/%s: the try broke off (%s: %s)" % (name, n, type(e).__name__, e))
            try:
                with open(os.path.join(STATE, "roster.json")) as f:
                    stop(*[k for k in json.load(f) if k != "ROUTE"])  # one try's lanes never run beside the next one's
            except (OSError, ValueError):
                pass
            if not t.bad:
                whole.add(name)
                break
    print("---- %s, model %s: steps passed out of tries" % (CLI, MODEL))
    for (name, label), (ok, of) in COUNT.items():
        word = "PASS" if ok == of else "SOMETIMES" if ok else "FAIL"
        print("%s %d/%d %s: %s" % (word, ok, of, name, label))
    lost = [n for n in sys.argv[2].split(",") if n not in whole]
    for name in lost:
        print("FAIL %s: no try got through all of it" % name)
    return 1 if lost else 0


if __name__ == "__main__":
    sys.exit(main())
