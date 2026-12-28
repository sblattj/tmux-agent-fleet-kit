#!/usr/bin/env python3
"""fleet acp handoff (issue #298): headed mode by handing an ACP lane's session to the CLI's native TUI and back.

    fleet acp handoff NAME [--stop] [--here] [--no-reopen] [--no-proof] [--wait S]
        Refused while NAME's ACP host is live (it holds the session's writer lock) unless --stop, which stops the host
        first. Then take $FLEET_STATE/acp/<sid>.writer (kind tui), run today's native resume script (fleet reopen NAME
        --native-script: the tmux transport's window script, danger flags and role flags included; codex gets
        --no-daemon) in a new tmux window of the fleet session (--here: in this terminal), and when the TUI exits
        release the lock and reopen the host with session/load (fleet reopen NAME). --no-reopen leaves the host down.
        A claude lane's transcript is checked for a forked conversation after the TUI exits (one branch expected).
    fleet_acp_handoff.py run NAME --script S [--no-reopen] [--no-proof]
        the pane side of a handoff (internal)
    fleet_acp_handoff.py run-env FILE run NAME ...
        the same, with the window's env read from FILE (0600, deleted on read), never from tmux's argv (internal)
    fleet_acp_handoff.py branches JSONL     claude transcript: how many prompts fork off an earlier prompt that already
                                            has a successor (0 = one branch); exit 1 on a fork
    fleet_acp_handoff.py writer SID         the writer lock record of a session, with held true|false

State: $FLEET_STATE/acp/NAME.handoff.json {state: starting|tui|refused|reopening|done|failed, pid, pidStart, sessionId, pane,
cli, since, tuiRc, forks, reopen}. A live handoff (state tui, pid alive) counts as the lane being alive.

Why a lock: no CLI supports two live writers on one session. claude forks the transcript silently, kiro refuses the
second writer, codex locks the TUI read-only (design 2.4). The host takes the same lock (kind host) before
session/load or after session/new, so a reopen while the TUI runs is refused, and a handoff while the host runs is too.
"""
import collections
import glob
import json
import os
import shlex
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fleet_acp_host as H  # noqa: E402
import fleet_move  # noqa: E402  the lane lock

ROOT = os.path.dirname(HERE)
PASS_ENV = ("PATH", "HOME", "USER", "LANG", "TERM", "TMPDIR", "CODEX_HOME", "KIRO_HOME", "CLAUDE_CONFIG_DIR",
            "XDG_STATE_HOME", "XDG_CONFIG_HOME")


def die(msg, rc=1):
    print("FAIL %s" % msg, file=sys.stderr)
    sys.exit(rc)


def state_dir():
    return os.environ.get("FLEET_STATE") or os.path.dirname(H.acp_dir())


def roster():
    try:
        with open(os.path.join(state_dir(), "roster.json")) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def fleet_bin():
    return os.environ.get("FLEET_BIN") or os.path.join(ROOT, "bin", "fleet")


def hpath(name):
    return os.path.join(H.acp_dir(), name + ".handoff.json")


def read_handoff(name):
    return H.read_json(hpath(name))


def write_handoff(name, **kw):
    d = read_handoff(name)
    d.update(kw)
    d["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    os.makedirs(H.acp_dir(), exist_ok=True)
    tmp = hpath(name) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, hpath(name))
    return d


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def handoff_live(name):
    """A handoff TUI holds the lane now: its pane-side process lives and its state is starting or tui. A process that
    started at another time than the one recorded only has its number, as after a power cut (#1053)."""
    d = read_handoff(name)
    if d.get("state") not in ("starting", "tui") or not pid_alive(d.get("pid")):
        return False
    start = H.proc_start(d["pid"]) if d.get("pidStart") else None
    return start is None or start == d["pidStart"]


def session_of(name, e):
    sid = e.get("session_id")
    if not sid:
        try:
            with open(H.paths(name)["status"]) as f:
                sid = json.load(f).get("sessionId")
        except (OSError, ValueError):
            sid = None
    return sid


# ------------------------------------------------------------------ claude transcript: one branch
# entries a single writer adds beside its next prompt: an interrupt marker, bash-mode input and output
NOT_PROMPTS = ("[Request interrupted by user", "<bash-input>", "<bash-stdout>", "<bash-stderr>", "<local-command-")


def is_prompt(e):
    """A turn a writer typed: a user entry with text (not a tool result, meta, a compaction summary, an interrupt
    marker or bash-mode lines)."""
    if e.get("type") != "user" or e.get("isMeta") or e.get("isSidechain") or e.get("isCompactSummary"):
        return False
    c = (e.get("message") or {}).get("content")
    if isinstance(c, list):
        blocks = [b for b in c if isinstance(b, dict)]
        if any(b.get("type") == "tool_result" for b in blocks):
            return False
        texts = [b.get("text") or "" for b in blocks if b.get("type") == "text"]
        if not texts:
            return False
        c = texts[0]
    if not isinstance(c, str):
        return False
    return not c.lstrip().startswith(NOT_PROMPTS)


def forks(path):
    """Prompts whose nearest earlier prompt (up the parentUuid chain, across compaction boundaries) already has another
    prompt after it. Two writers on one claude session append sibling chains under one prompt (design 2.4, C:36);
    one writer at a time keeps every prompt's successor unique. Roots (a first prompt, a compaction restart) are not
    counted. A rewind in the TUI (esc esc, then a new prompt) is a fork too, so the handoff compares the count before
    and after the TUI rather than expecting 0. Returns [{parent, children: [uuid...]}]."""
    ents, order = {}, []
    with open(path) as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict) and e.get("uuid") and not e.get("isSidechain"):
                ents[e["uuid"]] = e
                order.append(e["uuid"])
    kids = collections.defaultdict(list)
    for u in order:
        if not is_prompt(ents[u]):
            continue
        q, seen = ents[u].get("parentUuid") or ents[u].get("logicalParentUuid"), set()
        while q and q in ents and not is_prompt(ents[q]) and q not in seen:
            seen.add(q)
            q = ents[q].get("parentUuid") or ents[q].get("logicalParentUuid")
        if q and q in ents:
            kids[q].append(u)
    return [{"parent": k, "children": v} for k, v in kids.items() if len(v) > 1]


def claude_transcript(sid):
    if not sid or not isinstance(sid, str):  # a damaged roster row's id names no transcript (#479)
        return None
    home = os.environ.get("FLEET_CLAUDE_HOME") or os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    hits = glob.glob(os.path.join(home, "projects", "*", sid + ".jsonl"))
    return hits[0] if hits else None


# ------------------------------------------------------------------ the native script
def native_script(name, noproof):
    """The tmux transport's window script for this lane, from fleet reopen NAME --native-script (it calls the launcher
    with --dry-run --transport tmux and the reopen's own flags, so today's danger, role and env flags all come along).
    Returned with the text an OpenCode script's config names in launch/NAME.tools.md, which a dry run doesn't write."""
    argv = [fleet_bin(), "reopen", name, "--native-script"] + (["--no-proof"] if noproof else [])
    env = dict(os.environ, FLEET_ROLE="")
    p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, env=env)
    if p.returncode != 0:
        die("could not build the native resume script for %s: %s" % (name, (p.stderr or p.stdout).strip()[-400:]))
    def section(head):
        body, on = [], False
        for line in p.stdout.splitlines():
            if on and line.startswith("## "):
                break
            if on:
                body.append(line)
            on = on or line.startswith(head)
        return "\n".join(body)
    body = section("## script ")
    if not body:
        die("fleet reopen %s --native-script printed no script" % name)
    # Codex's native launcher already disables the daemon, so the writer is released when its pane exits.
    return body + "\n", section("## tools text ")


# ------------------------------------------------------------------ handoff (caller side)
def take_over(name, sid, cli, stop, noproof):
    """Stop the host if it runs, and write the handoff's script and its record, state starting -> (script, what to add to
    a later error). Under the lane lock (issue #494): a stop or park before that record would say OK, and the TUI would
    open after it. From the record on both see the handoff themselves (handed_off in fleet_acp_host.py)."""
    if handoff_live(name):
        d = read_handoff(name)
        die("%s is already handed off (pid %s, pane %s): one writer per session" % (name, d.get("pid"), d.get("pane")))
    live = H.alive(name)
    if live and not stop:
        die("%s's ACP host is live and holds the writer lock on session %s; handoff refused "
            "(fleet acp handoff %s --stop ends the host first)" % (name, sid, name))
    script, tools = native_script(name, noproof)  # before anything stops: a failure here changes nothing
    if live:
        try:
            H.request(name, {"verb": "stop"}, 30.0)
        except (OSError, ValueError):
            pass
        # the socket closes before the host process exits: wait for the lock too (the host lets go of it on exit)
        until = time.time() + H.secs(os.environ.get("FLEET_ACP_STOP_WAIT")) + 15
        while (H.alive(name) or H.writer_info(sid).get("kind") == "host" and H.writer_info(sid).get("held")) \
                and time.time() < until:
            time.sleep(0.1)
        if H.alive(name):
            die("%s's ACP host did not stop; handoff refused" % name)
    down = "; the host is down: fleet reopen %s" % name if stop else ""
    w = H.writer_info(sid)
    if w.get("held"):
        die("session %s has another writer (%s pid %s, since %s); handoff refused%s"
            % (sid, w.get("kind"), w.get("pid"), w.get("since"), down))
    sh = os.path.join(H.acp_dir(), name + ".handoff.sh")
    with open(sh, "w") as f:
        f.write(script)
    os.chmod(sh, 0o700)
    if tools:
        md = os.path.join(state_dir(), "launch", name + ".tools.md")
        os.makedirs(os.path.dirname(md), exist_ok=True)
        with open(os.open(md, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write(tools + "\n")
    write_handoff(name, state="starting", sessionId=sid, cli=cli, pid=None, pidStart=None, pane=None, tuiRc=None, forks=None,
                  reopen=None, since=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    return sh, down


def handoff(argv):
    name, stop, here, noreopen, noproof, wait = None, False, False, False, False, 20.0
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--stop":
            stop = True
        elif a == "--here":
            here = True
        elif a == "--no-reopen":
            noreopen = True
        elif a == "--no-proof":
            noproof = True
        elif a == "--wait":
            i += 1
            wait = float(argv[i])
        elif a.startswith("-"):
            die("unknown flag %s" % a, 2)
        else:
            name = a
        i += 1
    if not name:
        die("usage: fleet acp handoff NAME [--stop] [--here] [--no-reopen] [--no-proof] [--wait S]", 2)
    role = os.environ.get("FLEET_ROLE") or ""
    if role and role != "route":  # it stops and reopens a lane: ROUTE's (or the human's) call, like fleet reopen
        die("role %s can't hand off %s (ROUTE or the human only)" % (role, name))
    e = roster().get(name)
    if not e:
        die("no lane named %s in the roster" % name)
    if e.get("transport") != "acp":
        die("%s is not an ACP lane (transport %s): its pane already runs the native TUI" % (name, e.get("transport") or "tmux"))
    cli = e.get("cli") or "claude"
    if cli == "agy":  # its settings and its guard hook are files of a real start, which the printed script doesn't write (#436)
        die("%s is an agy lane, and agy has no handoff to its own TUI; nothing changed" % name)
    sid = session_of(name, e)
    if not sid:
        die("%s has no session id yet" % name)
    try:
        with fleet_move.lane_lock(name):
            sh, down = take_over(name, sid, cli, stop, noproof)
    except fleet_move.Refused as x:
        die(str(x))
    run_argv = [sys.executable, os.path.abspath(__file__), "run", name, "--script", sh] + \
        (["--no-reopen"] if noreopen else []) + (["--no-proof"] if noproof else [])
    if here:
        return run(run_argv[3:])
    sock, sess = os.environ.get("FLEET_TMUX_SOCKET", ""), os.environ.get("FLEET_TMUX_SESSION", "fleet")
    tm = ["tmux"] + (["-uL", sock] if sock else ["-u"])
    # issue #1023: the window's env goes in a 0600 file its command reads and deletes, never tmux's argv (-e NAME=value
    # is public to any local ps, and FLEET_* can hold a key, e.g. FLEET_LOCAL_MODEL_KEY)
    envs = {k: v for k, v in os.environ.items()
            if (k.startswith(("FLEET_", "STUB_")) or k in PASS_ENV) and k != "FLEET_ROLE"}
    import tempfile
    os.makedirs(os.path.join(state_dir(), "acp"), exist_ok=True)
    efd, envf = tempfile.mkstemp(prefix=".handoff-env-", suffix=".json", dir=os.path.join(state_dir(), "acp"))
    with os.fdopen(efd, "w") as f:
        json.dump(envs, f)
    run_argv = run_argv[:2] + ["run-env", envf] + run_argv[2:]
    has = subprocess.run(tm + ["has-session", "-t", "=" + sess], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # an all-ACP fleet may have no tmux session yet: the handoff window starts it
    where = ["new-window", "-t", "=%s:" % sess] if has.returncode == 0 else ["new-session", "-d", "-s", sess]
    import fleet_mesh  # issue #725: a new-session inside a systemd .service unit starts its server in a scope
    p = subprocess.run(fleet_mesh.scoped_tmux_argv(tm + where + ["-P", "-F", "#{pane_id}", "-n", name + "-tui", "-c",
                                                         e.get("dir") or os.getcwd()] + [shlex.join(run_argv)]),
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    if p.returncode != 0:
        try:
            os.unlink(envf)
        except OSError:
            pass
        write_handoff(name, state="failed", error="tmux new-window: %s" % p.stderr.strip())
        die("could not open the handoff window: %s%s" % (p.stderr.strip(), down))
    pane = p.stdout.strip()
    until = time.time() + wait
    while time.time() < until:
        d = read_handoff(name)
        if d.get("state") in ("tui", "refused", "failed", "done"):
            break
        time.sleep(0.1)
    d = read_handoff(name)
    if d.get("state") != "tui":
        die("handoff of %s did not start (state %s): %s%s" % (name, d.get("state"), d.get("error") or "", down))
    print("OK %s handoff cli=%s session=%s pane=%s writer=tui pid=%s; when the TUI exits the host reopens%s"
          % (name, cli, sid, pane, d.get("pid"), " (no: --no-reopen)" if noreopen else ""))
    return 0


# ------------------------------------------------------------------ run (pane side)
def run(argv):
    name, script, noreopen, noproof = None, None, False, False
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--script":
            i += 1
            script = argv[i]
        elif a == "--no-reopen":
            noreopen = True
        elif a == "--no-proof":
            noproof = True
        else:
            name = a
        i += 1
    d = read_handoff(name)
    sid, cli = d.get("sessionId"), d.get("cli")
    if not (name and script and sid):
        die("run: no handoff state for %s" % name, 2)
    fd = H.take_writer(sid, "tui", name)
    if fd is None:
        w = H.writer_info(sid)
        write_handoff(name, state="refused", pid=os.getpid(),
                      error="session %s has another writer (%s pid %s)" % (sid, w.get("kind"), w.get("pid")))
        die("session %s has another writer (%s pid %s); handoff refused" % (sid, w.get("kind"), w.get("pid")))
    tpath = claude_transcript(sid) if cli == "claude" else None
    base = len(forks(tpath)) if tpath else 0
    write_handoff(name, state="tui", pid=os.getpid(), pidStart=H.proc_start(os.getpid()),
                  pane=os.environ.get("TMUX_PANE"), forksBefore=base)
    # the TUI inherits the lock's fd: if this process dies first, the TUI still holds the session
    rc = subprocess.run(["bash", script], pass_fds=(fd,)).returncode
    os.close(fd)
    # a child the TUI left running (a daemon, an MCP server) inherited the lock: give it a bounded moment to go
    until = time.time() + float(os.environ.get("FLEET_ACP_HANDOFF_LOCK_WAIT", "15"))
    while H.writer_info(sid).get("held") and time.time() < until:
        time.sleep(0.2)
    if H.writer_info(sid).get("held"):
        write_handoff(name, state="failed", tuiRc=rc,
                      error="the TUI exited but a process it left behind still holds %s" % H.writer_path(sid))
        die("%s: the TUI exited but a process it left behind still holds the writer lock %s (lsof it); "
            "the host stays down until it is free (fleet reopen %s)" % (name, H.writer_path(sid), name))
    out = {"state": "reopening" if not noreopen else "done", "tuiRc": rc}
    if cli == "claude":
        t = claude_transcript(sid)
        if t:
            n = len(forks(t))
            out["forks"] = n - base  # new forks while the TUI held the session
            if n > base:
                print("WARN %s: the claude transcript gained %d fork(s) during the handoff (%s): a second writer, or a "
                      "rewind in the TUI" % (name, n - base, t))
    write_handoff(name, **out)
    if noreopen:
        print("OK %s handoff done (tui rc=%s); the host stays down (--no-reopen)" % (name, rc))
        return 0
    env = dict(os.environ, FLEET_ROLE="")
    p = subprocess.run([fleet_bin(), "reopen", name] + (["--no-proof"] if noproof else []), env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    ok = p.returncode == 0 and H.alive(name)
    write_handoff(name, state="done" if ok else "failed", reopen={"rc": p.returncode, "out": p.stdout.strip()[-800:]})
    print(p.stdout.strip())
    if not ok:
        print("FAIL %s: the ACP host did not come back after the handoff (fleet reopen %s)" % (name, name))
        if sys.stdin.isatty() and os.environ.get("TMUX_PANE"):
            try:
                input("press Enter to close this window ")
            except EOFError:
                pass
        return 1
    return 0


def main(argv):
    if argv and argv[0] == "handoff":
        argv = argv[1:]
        return handoff(argv)
    if not argv:
        sys.exit(__doc__)
    cmd, rest = argv[0], argv[1:]
    if cmd == "run-env":  # run-env FILE run NAME ...: the handoff window's env from a 0600 file, then run (#1023)
        if len(rest) < 2:
            die("usage: fleet_acp_handoff.py run-env FILE run NAME --script S", 2)
        try:
            with open(rest[0]) as f:
                extra = json.load(f)
        finally:
            try:
                os.unlink(rest[0])
            except OSError:
                pass
        os.execve(sys.executable, [sys.executable, os.path.abspath(__file__)] + rest[1:], dict(os.environ, **extra))
    if cmd == "run":
        return run(rest)
    if cmd == "branches":
        if not rest:
            die("usage: fleet_acp_handoff.py branches JSONL", 2)
        f = forks(rest[0])
        print(json.dumps({"forks": len(f), "at": f[:5]}))
        return 1 if f else 0
    if cmd == "writer":
        if not rest:
            die("usage: fleet_acp_handoff.py writer SID", 2)
        print(json.dumps(H.writer_info(rest[0])))
        return 0
    return handoff(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]) or 0)
