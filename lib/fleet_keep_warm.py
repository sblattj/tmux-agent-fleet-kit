#!/usr/bin/env python3
"""Issue #1076: keep the prompt cache of a quiet Claude desk or lane, so its next turn does not pay for all of it again.

  fleet keep-warm [--json]           each session's pings, what they cost and what they saved. Read-only.
  fleet keep-warm --dry-run [--json] each live session: would be kept warm now, or why not. Starts nothing.
  fleet keep-warm tick               the schedule's keep-warm job, every 2 minutes.

Off by default: only a role that roles.toml [keep_warm] names is ever looked at, and without one the schedule does not
start the job.

Claude's cache holds a conversation for an hour after it was last read, and any request that starts with the same text
reads it. So a ping is not typed into the session. It is a throwaway copy of it: `claude -p --resume --fork-session
--no-session-persistence` with one fixed line that asks for "ok". The session's window, transcript, inbox, goal and
clocks see nothing of it, so nothing that counts idle time can take a ping for work.

What holds the copy to that:
- Its command comes from the live process, with the same system prompt, tools, model, effort, version and account, or
  the cache would not match. A flag this file does not know is a reason to skip.
- Its settings ask for permission before every tool, its permission mode answers each ask with no, and its hooks and MCP
  servers are off. The sandbox's own yes to Bash, which no ask rule stops, is taken back. The tools stay listed, since they are part of the cached text. The advisor runs at the API, where no
  permission is asked, so its setting is emptied. One turn at most.
- Its environment has no FLEET_* or TMUX, and its command line has no --name and no session id (the path of a rules file
  may hold the lane's name), so nothing takes it for the lane.
- One at a time in the whole fleet, one try, TIMEOUT seconds, and its process group is killed after it. A run that was
  killed itself leaves copy.json, and the next one ends what it names.

why_not() has every rule. A ping goes out only while the cache still lives by the transcript's own times. One that did
not read the cache after all, or got another answer than "ok", is written down and is the last one until the session
works again, so the worst case is one full write of the context for each quiet stretch.

State: $FLEET_STATE/keep-warm/NAME.json (this quiet stretch), account.json (since when which login), copy.json (the copy
that runs now), errors.json (the last trouble with each session),
shares.json (how full each account was, from the status line) and
pings.jsonl (one line a ping, and one for each return to work after pings). `fleet burn` reads transcripts, and a
copy leaves none, so its tokens are only here.
"""
import argparse
import fcntl
import glob
import hashlib
import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fleet_compact_loop as cl  # noqa: E402
import fleet_idle_compact as ic  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_name_holder as holder  # noqa: E402
import fleet_pause as pause  # noqa: E402
import fleet_roles as roles  # noqa: E402
import fleet_session_owner as owner  # noqa: E402
import fleet_stopped as stopped  # noqa: E402

CACHE = 3600         # seconds the cache lives after a read
MARGIN = 120         # of those, kept back for the start of the copy and for clocks that differ
LEAST = 50000        # tokens of context: under this a reload costs too little to bother
TIMEOUT = 90
GAP = 900            # seconds between two runs after which the account may have changed and changed back
BUDGET = 300         # seconds a run may go on starting copies
HIT = 0.9            # the part of the context a ping has to find in the cache
PROMPT = "Automatic cache check. Do nothing and call no tool: reply with only the word ok."
UNFINISHED = "did not finish"
SETTINGS_COMMAND = re.compile(r"<command-name>\s*/?(?:model|effort|fast|config|advisor)\s*</command-name>")
PICKED = re.compile(r"^\W*(?:Model|Effort|Fast mode)(?: level)? (?:set to|ON|OFF)\b", re.I)
# what a launch command may hold. One of these flags shapes the cached text, so the copy gets it too
SAME = {"--disallowed-tools", "--disallowedTools", "--allowed-tools", "--allowedTools", "--tools", "--add-dir",
        "--append-system-prompt", "--append-system-prompt-file", "--system-prompt", "--system-prompt-file", "--agent",
        "--agents", "--betas"}
# these the copy gets its own of, or must not have
OWN = {"--name", "-n", "--session-id", "--resume", "-r", "--plugin-dir", "--mcp-config", "--permission-mode",
       "--settings", "--model", "--effort"}
OWN_BARE = {"--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--continue", "-c",
            "--fork-session", "--strict-mcp-config", "--verbose"}
MAYBE = {"--resume", "-r"}  # may stand without a value. The value of any other flag may start with a dash
MANY = {"--disallowed-tools", "--disallowedTools", "--allowed-tools", "--allowedTools", "--tools", "--add-dir",
        "--betas", "--mcp-config"}  # flags that take several values


# ---------------------------------------------------------------- one record per session, and the log

def state(*name):
    return os.path.join(mesh.state_dir(), "keep-warm", *name)


def record(name, sid):
    """This quiet stretch of the session: {session_id, called, n, warm, bad, at, context, skip}. {} for another session.
    `called` is its last model call, `warm` when a ping last read its cache, `at` when the last ping went out, `bad` why
    no more of them do, `skip` why the last run sent none."""
    d = cl.read_json(state(mesh._check_name(name) + ".json"))
    return d if d.get("session_id") == sid else {}


def write_record(name, d):
    os.makedirs(state(), exist_ok=True)
    mesh._atomic_write(state(mesh._check_name(name) + ".json"), json.dumps(d) + "\n")


def append(row):
    os.makedirs(state(), exist_ok=True)
    with open(state("pings.jsonl"), "a") as f:
        f.write(json.dumps(row) + "\n")


def logged():
    out = []
    try:
        with open(state("pings.jsonl")) as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    out.append(row)
    except OSError:
        pass
    return out


# ---------------------------------------------------------------- what the transcript says

def read(sid):
    """The session's model calls and what came after the last one, or None: no call can be read. Of each call: `end`,
    its last row; `start`, the message before it, which is when its cache was read at the earliest (0: not in what was read);
    its tokens."""
    calls, before, out = [], 0.0, {"compact": False, "changed": False, "failed": False, "kind": None}
    for r in stopped.rows(sid):
        at = cl.epoch(r.get("timestamp") or 0)
        if r.get("type") == "system" and r.get("subtype") == "compact_boundary":
            out["compact"] = True
        text = ic.text_of(r.get("content") or ic.table(r.get("message")).get("content"))
        if r.get("type") in ("user", "system") and SETTINGS_COMMAND.search(text):
            out["changed"] = True
        kind = stopped.main_row(r)
        if kind in ("user", "error"):
            out["failed"] = kind == "error"
        m = ic.table(r.get("message"))
        u = ic.table(m.get("usage"))
        got = {k: cl.num(u.get(v)) for k, v in (("in", "input_tokens"), ("read", "cache_read_input_tokens"),
                                                ("write", "cache_creation_input_tokens"))}
        if kind == "reply" and sum(got.values()):
            out["failed"] = False
            if calls and m.get("id") and calls[-1]["id"] == m["id"]:
                calls[-1]["end"] = at
            else:
                calls.append(dict(got, id=m.get("id"), start=before, end=at))
                out.update(compact=False, changed=False)
            made = ic.table(u.get("cache_creation"))
            hour, short = cl.num(made.get("ephemeral_1h_input_tokens")), cl.num(made.get("ephemeral_5m_input_tokens"))
            if hour or short:
                out["kind"] = "1h" if hour and not short else "5m"
            out.update(model=r.get("requestedModel") or m.get("model"), effort=r.get("effort"), version=r.get("version"))
        if at and r.get("type") in ("user", "assistant") and not r.get("isSidechain"):
            before = at  # other rows (a queued message, a title) are written while a call runs
    if not calls:
        return None
    last = calls[-1]
    return dict(out, calls=calls, called=last["end"], start=last["start"], context=last["in"] + last["read"] + last["write"])


# ---------------------------------------------------------------- the copy's command

class Skip(Exception):
    pass


def live(sid):
    """(its row under sessions/, argv, env) of the Claude process that runs the session now."""
    for p in glob.glob(os.path.join(glob.escape(mesh._claude_home()), "sessions", "*.json")):
        d = cl.read_json(p)
        if d.get("sessionId") != sid or not isinstance(d.get("pid"), int):
            continue
        got = holder.procargs(d["pid"])
        if not (got and got[0] and d.get("cwd")) or claude_at(got[0]) is None:
            continue  # an old row whose pid is another program's by now
        env = dict(kv.split("=", 1) for kv in got[1] if "=" in kv)
        if not env.get("PATH"):
            raise Skip("the environment of its Claude can't be read")
        return d, got[0], env
    raise Skip("its Claude process can't be found")


def claude_at(argv):
    return next((i for i, a in enumerate(argv[:3]) if os.path.basename(a) == "claude"), None)


def split(argv):
    """(the command that starts Claude, the flags the copy shares, {flag: value} of the others) of a live argv."""
    at = claude_at(argv)
    if at is None:
        raise Skip("can't tell how its Claude was started")
    same, own, rest = [], {}, argv[at + 1:]
    while rest:
        a = rest.pop(0)
        if a == "--":
            break  # its first prompt
        if not a.startswith("-"):
            continue
        flag, eq, value = a.partition("=")
        if a in OWN_BARE:
            continue
        if flag not in SAME and flag not in OWN:
            raise Skip("it was started with %s, which this version does not know" % flag[:40])
        values = [value] if eq else []
        if not eq and rest and flag not in MANY and flag not in MAYBE:
            values.append(rest.pop(0))
        while not eq and rest and not rest[0].startswith("-") and (not values or flag in MANY):
            values.append(rest.pop(0))
        if flag in SAME:
            same += [a] if eq else [flag] + values
        else:
            own[flag] = values[0] if values else ""
    return argv[:at + 1], same, own


def binary(start, version, env):
    """START with a Claude of the VERSION the session runs: an update swaps the link under a running session, and
    another version has another system prompt. The installer keeps the older ones next to the new one."""
    path = shutil.which(start[-1], path=env.get("PATH")) or start[-1]
    try:
        p = subprocess.run(start[:-1] + [path, "--version"], capture_output=True, text=True, timeout=20, env=env,
                           stdin=subprocess.DEVNULL)
        now = (p.stdout.split() or [""])[0]
    except (OSError, subprocess.SubprocessError):
        now = ""
    if version and now == version:
        return start[:-1] + [path]
    older = os.path.join(os.path.dirname(os.path.realpath(path)), str(version))
    if version and os.path.basename(os.path.realpath(path)) == now and os.access(older, os.X_OK):
        return [older]
    raise Skip("it runs Claude %s, and %s is installed now" % (version or "of an unknown version", now or "none that answers"))


def settings_of(value, cwd):
    if not value:
        return {}
    try:
        if not value.lstrip().startswith("{"):
            with open(os.path.join(cwd, value)) as f:
                value = f.read()
        d = json.loads(value)
        if isinstance(d, dict):
            return d
    except (OSError, ValueError):
        pass
    raise Skip("the settings it was started with can't be read")


def plan(sid, got):
    """What starts the copy: {start, same, model, effort, settings, env, cwd}. Raises Skip."""
    row, argv, env = live(sid)
    cwd, version = row["cwd"], row.get("version")
    start, same, own = split(argv)
    if version and got["version"] and version != got["version"]:
        raise Skip("it changed its Claude version after its last model call")
    if os.path.realpath(env.get("CLAUDE_CONFIG_DIR") or mesh._claude_home()) != os.path.realpath(mesh._claude_home()):
        raise Skip("it has a Claude folder of its own")
    if not 0 < cl.num(row.get("startedAt")) / 1000 <= got["called"]:
        raise Skip("no model call yet since its Claude was started")  # it may run another model, effort or prompt now
    model = got["model"]
    if not model:
        raise Skip("can't tell which model it runs")
    if own.get("--model", "").endswith("[1m]") and not model.endswith("[1m]"):
        model += "[1m]"
    s = settings_of(own.get("--settings"), cwd)
    s.pop("hooks", None)
    allowed = s.get("permissions") if isinstance(s.get("permissions"), dict) else {}
    box = s.get("sandbox") if isinstance(s.get("sandbox"), dict) else {}
    s.update(sandbox=dict(box, autoAllowBashIfSandboxed=False), disableAllHooks=True, advisorModel="",
             permissions=dict(allowed, ask=["*", "mcp__*"]), crossSessionInbound="refuse")  # Claude lists every session as a peer while it runs: this one takes no mail
    env = {k: v for k, v in env.items() if not k.startswith(("FLEET_", "TMUX"))
           and k != "CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS"}
    env["DISABLE_AUTOUPDATER"] = "1"
    return {"start": binary(start, version or got["version"], env), "same": same, "model": model, "settings": s,
            "effort": got["effort"] or own.get("--effort"), "env": env, "cwd": cwd}


def kill(p):
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass


def forget_row(pid):
    """A copy that was killed could not take back its row in Claude's list of sessions, nor its socket."""
    row = os.path.join(mesh._claude_home(), "sessions", "%d.json" % pid)
    sock = cl.read_json(row).get("messagingSocketPath")
    for p in (row, sock if isinstance(sock, str) and os.path.basename(sock) == "%d.sock" % pid else None):
        try:
            os.unlink(p or row)
        except OSError:
            pass


def end_leftover():
    """The copy of a run that was killed before it could end it. Called under the lock, so no run owns it any more."""
    if not os.path.exists(state("copy.json")):
        return
    left = cl.read_json(state("copy.json"))
    os.unlink(state("copy.json"))
    d, pid = left.get("dir"), left.get("pid")
    if not isinstance(d, str) or not os.path.basename(d).startswith("keep-warm."):
        return
    got = holder.procargs(pid) if isinstance(pid, int) else None
    ours = bool(got) and any(a.startswith(d + os.sep) for a in got[0])
    if ours:  # still that copy, not a later process with its pid
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
    if isinstance(pid, int) and (got is None or ours):
        forget_row(pid)
    shutil.rmtree(d, ignore_errors=True)


def run_copy(sid, how):
    """(the copy's answer, "") or (None, why). Leaves no process and no file behind."""
    d = tempfile.mkdtemp(prefix="keep-warm.")
    mesh._atomic_write(state("copy.json"), json.dumps({"dir": d}) + "\n")
    p = None
    try:
        talk, conf = os.path.join(d, "conversation.jsonl"), os.path.join(d, "settings.json")
        os.symlink(mesh._claude_transcript(sid), talk)
        with os.fdopen(os.open(conf, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
            json.dump(how["settings"], f)
        cmd = how["start"] + how["same"] + ["--settings", conf, "--model", how["model"]]
        cmd += ["--effort", how["effort"]] if how["effort"] else []
        cmd += ["--permission-mode", "dontAsk", "--strict-mcp-config", "--resume", talk, "--fork-session",
                "--no-session-persistence", "--max-turns", "1", "--output-format", "json", "-p", PROMPT]
        p = subprocess.Popen(cmd, cwd=how["cwd"], env=how["env"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, start_new_session=True)
        mesh._atomic_write(state("copy.json"), json.dumps({"dir": d, "pid": p.pid}) + "\n")
        end = time.time() + mesh._env_float("FLEET_KEEP_WARM_TIMEOUT", TIMEOUT)
        while True:
            try:
                out = p.communicate(timeout=0.5)[0]
                break
            except subprocess.TimeoutExpired:
                if time.time() > end:
                    return None, "no answer in time"
                if mesh.paused():
                    return None, "the fleet was paused"
        try:
            doc = json.loads(out)
        except ValueError:
            doc = None
        return (doc, "") if isinstance(doc, dict) else (None, "it ended without an answer (rc=%d)" % p.returncode)
    except OSError as e:
        return None, "it did not start (%s)" % type(e).__name__
    finally:
        if p:
            kill(p)  # what it started too
            p.stdout.close()  # not read to its end: a child in a session of its own may hold it open
            p.wait()
            forget_row(p.pid)
        shutil.rmtree(d, ignore_errors=True)
        try:
            os.unlink(state("copy.json"))
        except OSError:
            pass


def judge(doc, context):
    """(tokens, whether it read the cache, why it was no good ping or None) of a copy's answer."""
    u = ic.table(doc.get("usage"))
    t = {"in": cl.num(u.get("input_tokens")), "read": cl.num(u.get("cache_read_input_tokens")),
         "write": cl.num(u.get("cache_creation_input_tokens")), "out": cl.num(u.get("output_tokens"))}
    hit = t["read"] >= HIT * context
    said = str(doc.get("result") or "").strip().strip(".").lower()
    why = None
    if not t["read"] and not t["write"]:
        why = "failed: %s" % (doc.get("subtype") or "no tokens were used")
    elif not hit:
        why = "the cache was gone: it read %s of %s tokens" % (cl.tokens(t["read"]), cl.tokens(context))
    elif said != "ok" or doc.get("num_turns") != 1 or doc.get("is_error"):
        why = "it answered something else than ok"
    elif len(ic.table(doc.get("modelUsage"))) > 1:
        why = "it used a second model"
    return t, hit, why


# ---------------------------------------------------------------- why not

def key_of(ids):
    return hashlib.sha256("/".join(ids).encode()).hexdigest()[:12] if ids else None


def account_seen():
    """Each run notes which account is signed in and since when. A running session uses the new login from its next call
    on, while its transcript goes on naming the account it started with, so only the time tells whose cache its last
    call is in. After a gap in the runs nobody knows what happened in between: it counts from now."""
    ids, now = owner.signed_in_ids(), time.time()
    d = cl.read_json(state("account.json"))
    key = key_of(ids)
    since = d.get("since") if key and d.get("key") == key and now - cl.num(d.get("seen")) < GAP else now
    os.makedirs(state(), exist_ok=True)
    mesh._atomic_write(state("account.json"), json.dumps({"key": key, "since": since, "seen": now}) + "\n")


def account_reason(start):
    """The cache is the account's: the one signed in now has to be the one of the last call, sent at START. One near its
    limit must not spend on this."""
    d, ids = cl.read_json(state("account.json")), owner.signed_in_ids()
    if not ids:
        return "can't tell which account is signed in"
    stale = time.time() - cl.num(d.get("seen")) >= GAP  # only in a dry run: the next real run starts to count anew
    if d.get("key") != key_of(ids) or stale or start < cl.num(d.get("since")):
        return "no call yet since the account was seen signed in"
    import fleet_account_rollover as rollover
    mode, at = rollover.settings()
    if rollover.load_state().get("phase") in ("drain", "moving"):
        return "an account rollover is running"
    if mode != "off":
        r, why = rollover.reading()
        mine = ic.table(ic.table((r or {}).get("accounts")).get((r or {}).get("active")))
        used = mine.get("used")
        if used is None:
            why = why or rollover.BAD.get(mine.get("bad"), "")
            return "can't tell how full its account is%s" % (" (%s)" % why if why else "")
        if time.time() - cl.num(mine.get("fetched")) > rollover.stale_secs():
            return "can't tell how full its account is (macsub's reading is old)"
        if used >= at:
            return "its account is at %d%% of a usage limit" % used
    else:
        return share_reason(start, at)
    return None


def note_shares(row, now):
    """The status line's payload ROW, one entry per account. The payload names no account, but each has its own weekly
    reset. An idle session repeats what its last call was told, maybe about an account that is signed out: so accounts
    are kept apart, and within one window a share never goes down. An account whose plan has no 5-hour limit sends no such share."""
    import fleet_burn as burn
    limits = ic.table(row.get("rate_limits")) or row
    week, short = (burn.limit_sample(now, w.get("used_percentage"), w.get("resets_at"))
                   for w in (ic.table(limits.get(k)) for k in ("seven_day", "five_hour")))
    near = burn.VAULT_RESET_JITTER
    if not week or (short[2] > now + 5 * 3600 + near if short else limits.get("five_hour") is not None):
        return
    short = short or (now, 0, 0)
    os.makedirs(state(), exist_ok=True)
    with open(state("shares.lock"), "w") as lk:
        for left in range(10, -1, -1):  # a second at most: the status line waits for this
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if not left:
                    return
                time.sleep(0.1)
        rows = [r for r in shares() if max(r["weekReset"], r["reset"]) > now]
        old = next((r for r in rows if abs(r["weekReset"] - week[2]) <= near), None)
        new = {"weekReset": week[2], "week": week[1], "reset": short[2], "used": short[1], "at": now}
        if old:
            rows.remove(old)
            new["week"] = max(new["week"], old["week"])
            same = abs(old["reset"] - new["reset"]) <= near
            if old["used"] > new["used"] if same else old["reset"] > new["reset"]:
                new.update(reset=old["reset"], used=old["used"], at=old["at"])  # an old payload: no news
        mesh._atomic_write(state("shares.json"), json.dumps({"accounts": rows + [new]}) + "\n")


def shares():
    rows = cl.read_json(state("shares.json")).get("accounts")
    return [r for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict) and all(
        isinstance(r.get(k), (int, float)) for k in ("weekReset", "week", "reset", "used", "at"))]


def share_reason(start, at):
    """With no account rollover the status line is all that tells how full the account is. Which entry is the one signed
    in now is not known, so any account in a full 5-hour window counts, and a full week if it was heard of lately."""
    rows, now = shares(), time.time()
    late = [r for r in rows if r["at"] >= start - GAP]
    if not late:
        return "can't tell how full its account is (no status-line reading since its last call)"
    used = max([r["used"] for r in rows if r["reset"] > now] + [r["week"] for r in late if r["weekReset"] > now] + [0])
    return "its account is at %d%% of a usage limit" % used if used >= at else None


def moving(name):
    """A park, reopen, restart, move or goal re-arm of this session."""
    for i in pause.scan_commands():
        if i["kind"] in ("command", "move", "desk-restart", "goal-rearm") and i["name"] == name:
            return i["what"]
    return None


def picked(pane):
    """Whether the screen says, under the last answer, that a model was picked. The picker's shortcut writes no row in
    the transcript (Claude 2.1.358), only this line."""
    said = mesh._SGR.sub("", (mesh._read_screen(pane) or ("",))[0] or "").split("\n")
    last = max((i for i, ln in enumerate(said) if ln.lstrip().startswith(("\u23fa", "\u25cf"))), default=-1)
    return any(PICKED.match(ln) for ln in said[last + 1:])


def why_not(name, entry, f, limits, dry=False):
    """(None, facts) when this session gets a ping now, else (why, facts). facts: read(), plus `n`, `warm`, `how`."""
    after, most = limits
    cli, sid = entry.get("cli") or "claude", entry.get("session_id")
    if cli != "claude":
        return "left out: nobody has shown yet that %s's cache can be kept from outside" % cli, {}
    if entry.get("transport") == "acp":
        return "left out: an ACP lane", {}
    why = ic.not_resting(name, entry, f)
    if why:
        return why, {}
    if f.get("action") in ("park", "park-stalled", "forget"):
        return "fleet tick would park it", {}
    if f.get("goalState") in ("achieved", "stopped"):
        return "its goal is %s" % f["goalState"], {}
    why = moving(name)
    if why:
        return why, {}
    got = read(sid)
    if got is None:
        return "its transcript can't be read", {}
    import fleet_limit_resume
    if fleet_limit_resume.stop_row(sid):
        return "it sits at a usage limit", got
    if got["failed"]:
        return "its last model call failed", got
    if got["compact"]:
        return "it was compacted after its last model call", got
    if got["changed"]:
        return "its model or settings changed after its last model call", got
    if got["kind"] != "1h":
        return "its cache %s" % ("lives only minutes" if got["kind"] else "is of an unknown kind"), got
    if got["context"] < LEAST:
        return "context %s tokens, under %s" % (cl.tokens(got["context"]), cl.tokens(LEAST)), got
    rec = record(name, sid)
    same = rec.get("called") == got["called"]
    got.update(n=rec.get("n", 0) if same else 0, warm=rec.get("warm", 0) if same else 0)
    age = time.time() - max(got["start"], got["warm"])
    if age < after:
        return "quiet for %dm of %dm" % (max(0, age) // 60, after // 60), got
    if same and rec.get("bad"):
        return "its last ping was no good (%s)" % rec["bad"], got
    if got["n"] >= most:
        return "had its %d in a row" % most, got
    if age > CACHE - MARGIN:
        return "too late: its cache is gone or about to go", got
    if mesh.compaction_busy(sid):
        return "a compact is queued or running", got
    try:
        got["how"] = plan(sid, got)  # asks the installed Claude its version, which may take a while: so the rest comes last
    except Skip as e:
        return str(e), got
    why = account_reason(got["start"]) or moving(name) or ic.at_pane(name, entry, f, dry=dry)
    return why or ("its model was changed after its last model call" if picked(entry["pane"]) else None), got


def for_compact(name, entry, got):
    """For fleet idle-compact, GOT is its measure(): (when a ping last read the cache, whether another one is due).
    (0, False) while keep-warm is off for the role."""
    on = roles.keep_warm(entry.get("role") or "worker")
    if not on or (entry.get("cli") or "claude") != "claude":
        return 0, False
    rec = record(name, entry.get("session_id"))
    if rec.get("called") != got["called"]:
        rec = {"skip": rec.get("skip")}  # a skip from before its transcript was read names no call; the next run clears it
    warm = rec.get("warm", 0)
    age = time.time() - max(got["called"], warm)
    if rec.get("bad") == UNFINISHED and time.time() - rec.get("at", 0) < TIMEOUT + 30:
        return warm, True  # one runs right now
    # a ping that keep-warm skips, or that is minutes overdue, does not come: do not wait for it
    return warm, (not rec.get("bad") and not rec.get("skip") and rec.get("n", 0) < on[1] and got["context"] >= LEAST
                  and age < min(on[0] + 300, CACHE - MARGIN))


# ---------------------------------------------------------------- the ping

def ping(name, limits):
    """One ping if every rule still holds now. (sent, line)."""
    entry = mesh.load_roster().get(name) or {}
    why, got = why_not(name, entry, ic.facts([name]).get(name) or {}, limits)
    why = why or mesh.paused() or ic.fleet_wide()  # last, right before it goes out
    if why:
        return False, why
    sid, began = entry["session_id"], time.time()
    rec = {"session_id": sid, "called": got["called"], "n": got["n"] + 1, "warm": got["warm"], "bad": UNFINISHED,
           "at": began, "context": got["context"]}
    write_record(name, rec)  # before it starts: a run that dies half way is not tried again
    tokens, hit, why = {"in": 0, "read": 0, "write": 0, "out": 0}, False, UNFINISHED
    try:
        doc, failed = run_copy(sid, got["how"])
        tokens, hit, why = judge(doc, got["context"]) if doc is not None else (tokens, False, failed)
    finally:  # also when this run is told to end meanwhile
        rec.update(bad=why or None, warm=began if hit else got["warm"])
        write_record(name, rec)
        peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // (1024 * 1024 if sys.platform == "darwin" else 1024)
        append(dict(tokens, kind="ping", at=began, name=name, session_id=sid, context=got["context"], n=rec["n"],
                    ok=not why, why=why or None, seconds=round(time.time() - began, 1), mb=peak))
        line = "%s, %d of %d: read %s, wrote %s, out %d" % (
            why or "kept warm", rec["n"], limits[1], cl.tokens(tokens["read"]), cl.tokens(tokens["write"]), tokens["out"])
        mesh.log("keep-warm %s: %s" % (name, line))
    return True, line


def came_back(name, entry):
    """After pings, the session's own next call: write down once whether it found the cache."""
    sid = entry.get("session_id")
    rec = record(name, sid)
    if not rec.get("n"):
        return
    got = read(sid)
    if not got or got["called"] == rec["called"]:
        return
    # its first call after them, unless that is too far back to be in what was read
    known = got["calls"][0]["end"] <= rec["called"]
    first = next((c for c in got["calls"] if c["end"] > rec["called"]), None) if known else None
    write_record(name, {"session_id": sid})
    if first:
        gap = first["start"] - rec["called"]
        hit = first["read"] >= 0.5 * rec["context"]
        # within the hour its cache was there without us
        append({"kind": "back", "at": first["start"], "name": name, "session_id": sid, "gap": round(gap), "pings": rec["n"],
                "read": first["read"], "write": first["write"], "context": rec["context"],
                "avoided": first["read"] if hit and gap > CACHE else 0})


def note_skip(name, entry, why, called=None):
    """The record and fleet.log get a reason when it changes, not every 2 minutes. Not being due yet is no skip."""
    due = not why.startswith("quiet for ")
    rec = record(name, entry.get("session_id")) or {"session_id": entry.get("session_id")}
    if called and rec.get("called") != called:
        rec = {"session_id": rec["session_id"], "called": called, "skip": rec.get("skip")}
    if rec.get("skip") != (why if due else None):
        write_record(name, dict(rec, skip=why if due else None))
        if due:
            mesh.log("keep-warm %s: skipped: %s" % (name, why))


def sessions():
    """[(name, entry, (idle seconds, most) or None)] of the live sessions."""
    s = roles.load(warn=False)[0]
    return [(n, e, roles.keep_warm(e.get("role") or "worker", s)) for n, e in sorted(mesh.load_roster().items())
            if isinstance(e, dict) and (e.get("status") or "live") == "live"]


def alone(step, name, *rest, **named):
    """One session's trouble is not the others'. It is logged once, not every 2 minutes, until the step works again."""
    got = why = None
    try:
        got = step(name, *rest, **named)
    except Exception as e:  # noqa: BLE001
        why = "%s: %s" % (type(e).__name__, str(e)[:200])
    last, key = cl.read_json(state("errors.json")), "%s %s" % (name, getattr(step, "__name__", "step"))
    if last.get(key) != why:
        os.makedirs(state(), exist_ok=True)
        mesh._atomic_write(state("errors.json"), json.dumps(dict(last, **{key: why})) + "\n")
        if why:
            mesh.log("keep-warm %s: %s" % (name, why))
    return got


def wanted():
    """Whether a run has something to do. fleet_schedule.wanted() asks the same."""
    return bool(roles.keep_warm_roles()) or os.path.exists(state("copy.json"))  # a killed run left its copy behind


def tick():
    end_leftover()  # first: also when nothing is kept warm any more
    rows = [r for r in sessions() if r[2]]
    if not rows or mesh.paused() or ic.fleet_wide():
        return 0
    account_seen()
    end, seen = time.time() + BUDGET, ic.facts([r[0] for r in rows], keep=True)
    for name, entry, limits in rows:
        alone(came_back, name, entry)
        got = alone(why_not, name, entry, seen.get(name) or {}, limits)
        if got is None:
            continue
        if got[0]:
            alone(note_skip, name, entry, got[0], got[1].get("called"))
            continue
        if time.time() > end:
            break
        sent = alone(ping, name, limits)
        if sent and sent[0]:
            print("keep-warm %s: %s" % (name, sent[1]))
        elif sent:
            alone(note_skip, name, entry, sent[1])
    return 0


# ---------------------------------------------------------------- the commands

def dry_run(as_json=False):
    rows, seen, wide, out = sessions(), {}, None, []
    if any(r[2] for r in rows):
        wide, seen = mesh.paused() or ic.fleet_wide(), ic.facts([r[0] for r in rows])
    for name, entry, limits in rows:
        role, got = entry.get("role") or "worker", {}
        if limits:
            try:  # not alone(): a dry run writes nothing
                why, got = why_not(name, entry, seen.get(name) or {}, limits, dry=True)
            except Exception as e:  # noqa: BLE001
                why = "it could not be checked (%s: %s)" % (type(e).__name__, str(e)[:200])
            why = why or wide
        else:
            why = "off: roles.toml [keep_warm] names no time for %s" % role
        out.append({"name": name, "cli": entry.get("cli") or "claude", "role": role, "ping": not why, "why": why or None,
                    "context": got.get("context")})
    if as_json:
        print(json.dumps(out))
        return 0
    for r in out:
        print("skip  %s [%s]: %s" % (r["name"], r["cli"], r["why"]) if r["why"] else
              "PING  %s [%s] (context %s tokens)" % (r["name"], r["cli"], cl.tokens(r["context"])))
    if not out:
        print("no live session")
    return 0


def report(as_json=False):
    """Per session, over the last 24 hours and in all: pings, those that were no good, their tokens, and the returns to
    work that found the cache only because of them."""
    on = roles.keep_warm_roles()
    out, day = {}, time.time() - 86400
    for row in logged():
        for span in ("day", "all") if cl.num(row.get("at")) >= day else ("all",):
            t = out.setdefault(str(row.get("name")), {}).setdefault(span, dict.fromkeys(
                ("pings", "bad", "in", "read", "write", "out", "reloads", "avoided"), 0))
            if row.get("kind") == "ping":
                t["pings"] += 1
                t["bad"] += not row.get("ok")
                for k in ("in", "read", "write", "out"):
                    t[k] += cl.num(row.get(k))
            elif cl.num(row.get("avoided")):
                t["reloads"] += 1
                t["avoided"] += cl.num(row["avoided"])
    if as_json:
        print(json.dumps({"on": {r: dict(zip(("afterSec", "turns"), roles.keep_warm(r))) for r in on}, "sessions": out}))
        return 0
    print("keep warm: %s" % (", ".join("%s after %dm, at most %d in a row" % (
        (r, roles.keep_warm(r)[0] // 60, roles.keep_warm(r)[1])) for r in on) or "off (roles.toml [keep_warm])"))
    if not out:
        print("no pings yet")
        return 0
    line = "%-28s %-4s %5s %4s %8s %8s %6s %8s %8s"
    print(line % ("session", "", "pings", "bad", "read", "written", "out", "reloads", "avoided"))
    for name in sorted(out):
        for span, word in (("day", "24h"), ("all", "all")):
            t = out[name].get(span)
            if t:
                print(line % (name, word, t["pings"], t["bad"], cl.tokens(t["read"]), cl.tokens(t["in"] + t["write"]),
                              t["out"], t["reloads"], cl.tokens(t["avoided"])))
    print("tokens of the pings, and the context that a later turn read from the cache after more than an hour (an estimate: "
          "now and then a cache outlives the hour by itself)")
    return 0


def main(argv):
    ap = argparse.ArgumentParser(prog="fleet keep-warm", description="Keep the prompt cache of quiet Claude sessions (issue #1076).")
    ap.add_argument("cmd", nargs="?", choices=("tick",))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    o = ap.parse_args(argv)
    if o.dry_run or o.cmd != "tick":
        return one_line(dry_run if o.dry_run else report, o.json)
    if os.environ.get("FLEET_ROLE", "") not in ("", "route"):
        print("FAIL keep-warm tick: only the schedule, ROUTE or the human does that", file=sys.stderr)
        return 1
    if not wanted():
        return 0
    for sig in (signal.SIGTERM, signal.SIGHUP):  # the schedule's time limit, or a closed terminal: take the copy along
        signal.signal(sig, lambda n, _: sys.exit(128 + n))
    os.makedirs(state(), exist_ok=True)
    with open(state(".lock"), "a") as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)  # one copy at a time, and no two for one session
        except OSError:
            return 0
        return one_line(tick)


def one_line(run, *args):
    try:
        return run(*args)
    except Exception as e:  # noqa: BLE001
        print("FAIL keep-warm: %s" % (str(e) or e.__class__.__name__)[:300])
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
